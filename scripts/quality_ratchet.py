#!/usr/bin/env python3
"""CI ratchet: the code-quality counts of src/ may only go down.

Counts are recorded per file in scripts/quality_ratchet_baseline.json. A check fails when a count
rises, when a new file or module shows a violation, or when a count fell without the baseline being
updated, so an improvement stays locked in until the baseline is regenerated.

    python scripts/quality_ratchet.py           check: exit 0 pass, 1 fail
    python scripts/quality_ratchet.py --update  rewrite the baseline from the current tree

Ruff rules, counted per rule per file:
- SLF001: private member access.
- PLC2701: importing a private name.
- ANN401: Any in a signature.
- C901: too complex.
- PLR0915: too many statements.

The ruff version is pinned in CI; a ruff upgrade may move counts, so update the baseline with it.

Import cycles list every src/ module that sits in a cyclic import component, imports inside
functions included, so hiding an import in a function body cannot hide a cycle.
"""
from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BASELINE = REPO / "scripts" / "quality_ratchet_baseline.json"

#: Ruff rules the ratchet counts, per rule per file.
RULES: tuple[str, ...] = ("SLF001", "PLC2701", "ANN401", "C901", "PLR0915")

RuffCounts = dict[str, dict[str, int]]


def ruff_command() -> list[str]:
    found = shutil.which("ruff")
    return [found] if found else [sys.executable, "-m", "ruff"]


def _ruff_findings(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]] | None:
    if result.returncode != 0:
        return None
    try:
        findings = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return findings if isinstance(findings, list) else None


def run_ruff() -> list[dict[str, object]]:
    command = [
        *ruff_command(), "check", "src", "--preview", "--select", ",".join(RULES),
        "--output-format", "json", "--exit-zero", "--no-cache",
    ]
    result = subprocess.run(command, cwd=REPO, capture_output=True, text=True, check=False)
    findings = _ruff_findings(result)
    if findings is None:
        print(result.stderr, file=sys.stderr)
        raise SystemExit(2)
    return findings


def _relative(filename: str) -> str:
    path = Path(filename)
    if not path.is_absolute():
        path = REPO / path
    return path.relative_to(REPO).as_posix()


def ruff_counts() -> RuffCounts:
    counts: RuffCounts = {code: {} for code in RULES}
    for item in run_ruff():
        code = str(item.get("code", ""))
        path = _relative(str(item.get("filename", "")))
        files = counts.setdefault(code, {})
        files[path] = files.get(path, 0) + 1
    return counts


def _modules(src: Path) -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for path in sorted(src.rglob("*.py")):
        parts = list(path.relative_to(src).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules[".".join(parts)] = path
    return modules


def _resolve(name: str, modules: dict[str, Path]) -> str | None:
    while name and name not in modules:
        name = name.rpartition(".")[0]
    return name or None


def _collect_imports(node: ast.AST, pkg: str, modules: dict[str, Path], out: set[str]) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
            continue
        if isinstance(child, ast.Import):
            for alias in child.names:
                resolved = _resolve(alias.name, modules)
                if resolved:
                    out.add(resolved)
        elif isinstance(child, ast.ImportFrom):
            base = child.module or ""
            if child.level:
                parts = pkg.split(".")
                kept = parts[: len(parts) - (child.level - 1)]
                tail = [child.module] if child.module else []
                base = ".".join(kept + tail)
            for alias in child.names:
                resolved = _resolve(f"{base}.{alias.name}", modules)
                if resolved:
                    out.add(resolved)
        _collect_imports(child, pkg, modules, out)


def _import_edges(mod: str, path: Path, modules: dict[str, Path]) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    pkg = mod if path.name == "__init__.py" else mod.rpartition(".")[0]
    _collect_imports(tree, pkg, modules, out)
    out.discard(mod)
    return out


def _sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    counter = 0
    sys.setrecursionlimit(100000)

    def visit(vertex: str) -> None:
        nonlocal counter
        index[vertex] = low[vertex] = counter
        counter += 1
        stack.append(vertex)
        on_stack.add(vertex)
        for neighbour in graph[vertex]:
            if neighbour not in index:
                visit(neighbour)
                low[vertex] = min(low[vertex], low[neighbour])
            elif neighbour in on_stack:
                low[vertex] = min(low[vertex], index[neighbour])
        if low[vertex] == index[vertex]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == vertex:
                    break
            if len(component) > 1:
                components.append(component)

    for vertex in graph:
        if vertex not in index:
            visit(vertex)
    return components


def _cycles(src: Path) -> list[str]:
    modules = _modules(src)
    graph = {mod: _import_edges(mod, path, modules) for mod, path in modules.items()}
    cyclic: set[str] = set()
    for component in _sccs(graph):
        cyclic.update(component)
    return sorted(cyclic)


def _ruff_section(snapshot: dict) -> RuffCounts:
    section = snapshot.get("ruff", {})
    if not isinstance(section, dict):
        return {}
    return {
        str(code): {str(path): int(count) for path, count in files.items()}
        for code, files in section.items()
        if isinstance(files, dict)
    }


def _cycle_section(snapshot: dict) -> set[str]:
    modules = snapshot.get("lazy_import_cycles", [])
    return {str(module) for module in modules} if isinstance(modules, list) else set()


def _compare_counts(
    code: str, base: dict[str, int], now: dict[str, int],
    regressions: list[str], stale: list[str],
) -> None:
    for path in sorted(set(base) | set(now)):
        before, after = base.get(path, 0), now.get(path, 0)
        if after > before:
            regressions.append(f"{code} {path}: {before} -> {after}")
        elif after < before:
            stale.append(f"{code} {path}: {before} -> {after}")


def compare(baseline: dict, current: dict) -> tuple[list[str], list[str]]:
    """Return (regressions, stale): counts that rose or appeared, and counts that fell."""
    regressions: list[str] = []
    stale: list[str] = []
    base, now = _ruff_section(baseline), _ruff_section(current)
    for code in sorted(set(base) | set(now)):
        _compare_counts(code, base.get(code, {}), now.get(code, {}), regressions, stale)
    base_cycles, now_cycles = _cycle_section(baseline), _cycle_section(current)
    for module in sorted(now_cycles - base_cycles):
        regressions.append(
            f"import cycle: {module} joined a cycle (function-local imports included)"
        )
    for module in sorted(base_cycles - now_cycles):
        stale.append(f"import cycle: {module} left the cycles")
    return regressions, stale


def write_baseline(current: dict) -> None:
    payload = json.dumps(current, indent=2, sort_keys=True) + "\n"
    with open(BASELINE, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)


def print_summary(current: dict) -> None:
    counts = _ruff_section(current)
    for code in RULES:
        print(f"{code}: {sum(counts.get(code, {}).values())}")
    print(f"import-cycle modules: {len(_cycle_section(current))}")


def _print_lines(lines: list[str]) -> None:
    for line in lines:
        print(f"  {line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CI ratchet: the code-quality counts of src/ may only go down.",
    )
    parser.add_argument(
        "--update", action="store_true", help="rewrite the baseline from the current tree",
    )
    args = parser.parse_args(argv)
    current: dict = {"ruff": ruff_counts(), "lazy_import_cycles": _cycles(SRC)}
    if args.update:
        write_baseline(current)
        print(f"baseline written: {BASELINE.relative_to(REPO).as_posix()}")
        print_summary(current)
        return 0
    if not BASELINE.exists():
        print(f"no baseline at {BASELINE.relative_to(REPO).as_posix()}")
        print("create it with: python scripts/quality_ratchet.py --update")
        return 1
    baseline: dict = json.loads(BASELINE.read_text(encoding="utf-8"))
    regressions, stale = compare(baseline, current)
    if regressions:
        print("Quality ratchet: new violations (fix them; do not raise the baseline):")
        _print_lines(regressions)
        return 1
    if stale:
        print(
            "Quality ratchet: counts went down -- lock it in: "
            "python scripts/quality_ratchet.py --update"
        )
        _print_lines(stale)
        return 1
    print_summary(current)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
