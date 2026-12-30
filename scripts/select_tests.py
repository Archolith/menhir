#!/usr/bin/env python3
"""Pick the test files a change can affect, or say that every test must run.

CI runs this for each push to a pull request (.github/scripts/pr_scope.sh); the merge queue then
runs the whole suite, Windows and Python 3.13 included, before anything reaches main. Standard
library only, because CI calls it before any package is installed. By hand:

    python scripts/select_tests.py --base origin/main

A test file is picked when one of these holds:

- it changed, or a changed file is at most OFFLINE_HOPS imports away from it (ONLINE_HOPS with
  --online). Imports are followed through package re-exports to the module that defines the name;
  dotted `menhir.x.y` strings (monkeypatch targets) count as imports, and so do repository file
  names written in a test. Helpers under tests/ cost no hop.
- it reads the repository itself (censuses, baselines, parity and docs checks). Those fail from
  changes nothing links to them, so they always run.

Everything runs when a change touches shared test setup, removes a file, or touches a file that no
test leads to: an empty mapping is not evidence that no test is needed.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections import defaultdict, deque
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

#: From replaying 221 failed pull request runs of Oct-Dec 2026: offline, a third hop caught seven
#: runs' failures that two hops caught only in part or not at all. Online, two hops turned the same
#: runs red as three for about 60% of the time, and the online job is the slowest one.
OFFLINE_HOPS = 3
ONLINE_HOPS = 2

#: Shared test setup and dependencies: a change here can affect any test.
RUN_EVERYTHING = re.compile(
    r"(pyproject\.toml|pytest\.ini|uv\.lock|conftest\.py"
    r"|\.github/workflows/tests\.yml|\.github/scripts/.+|\.forgejo/.+|scripts/select_tests\.py"
    r"|tests/(__init__|conftest)\.py|tests/timing_files\.txt|tests/online_test_seconds\.json"
    r"|tests/_(falkor_query_log|full_suite_guard|neo4j_worker_uri|selection_plugin|shard_plugin|temp_cleanup|test_shard)\.py)"
)
#: Only the tests that read the repository look at these; those always run.
DOCS = re.compile(r"(docs/|\.agent/|changelog\.d/).+|(?!src/|tests/).+\.md")
#: Checked by another CI step on every push, not by a test file: the scanner wheel build and smoke
#: test, and the quality-ratchet job.
OTHER_CHECKS = frozenset({"scanner/hatch_build.py", "scripts/quality_ratchet_baseline.json"})

SOURCE_ROOTS = ("src/", "scanner/src/", "client/src/", "examples/")
TEST_ROOTS = ("tests/", "client/tests/")

_DOTTED_NAME = re.compile(r"\bmenhir(?:\.\w+)+")
_FILE_NAME = re.compile(r"[\w./-]*\w\.[A-Za-z]\w*\b|\.env\.example")
_LISTS_FILES = re.compile(r"\b(rglob|glob|iterdir|listdir|walk|ls-files|walk_packages|iter_modules)\b")
_READS_FILES = re.compile(r"read_text|read_bytes|open\(|runpy|getsource|ast\.parse|subprocess")
#: A file name shared by more files than this (``__init__.py``) links to none of them.
_MAX_SAME_NAME = 6


@dataclass(frozen=True)
class Facts:
    """What one Python file says about other files."""

    #: (level, module, name or None, bound name)
    imports: tuple[tuple[int, str, str | None, str], ...] = ()
    dotted: frozenset[str] = frozenset()
    files: frozenset[str] = frozenset()
    reads_repo: bool = False
    #: Holds a test marked `online`, so the graph-backed job runs it.
    online: bool = False


@dataclass
class Selection:
    """The verdict: every test (`everything`, with the reason) or only `tests`."""

    everything: bool
    reason: str
    tests: list[str] = field(default_factory=list)
    all_tests: list[str] = field(default_factory=list)


def read_facts(source: str) -> Facts:
    tree = ast.parse(source)
    imports: list[tuple[int, str, str | None, str]] = []
    dotted: set[str] = set()
    files: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [(0, a.name, None, a.asname or a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imports += [(node.level, module, a.name, a.asname or a.name) for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            dotted.update(_DOTTED_NAME.findall(node.value))
            files.update(_FILE_NAME.findall(node.value))
    lists = bool(_LISTS_FILES.search(source))
    finds_repo = "__file__" in source and (lists or bool(_READS_FILES.search(source)))
    reads_repo = finds_repo or (lists and "src" in source and "menhir" in source)
    return Facts(tuple(imports), frozenset(dotted), frozenset(files), reads_repo, "mark.online" in source)


def is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    in_tests = path.startswith(TEST_ROOTS)
    return in_tests and name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _module_name(path: str) -> str:
    root = next((r for r in SOURCE_ROOTS if path.startswith(r)), "")
    parts = path[len(root) : -len(".py")].split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


class ImportGraph:
    """Which repository files each Python file leads to directly."""

    def __init__(self, paths: Iterable[str], facts: dict[str, Facts]) -> None:
        self.facts = facts
        self._modules: dict[str, str] = {}
        for path in facts:
            self._modules.setdefault(_module_name(path), path)
        self._by_name: dict[str, list[str]] = defaultdict(list)
        for path in paths:
            self._by_name[path.rsplit("/", 1)[-1]].append(path)
        self.targets = {path: self._targets(path) for path in facts}

    def _absolute(self, path: str, level: int, module: str) -> str:
        if not level:
            return module
        parts = _module_name(path).split(".")
        drop = level - 1 if path.endswith("/__init__.py") else level
        base = parts[: len(parts) - drop]
        return ".".join([*base, module] if module else base)

    def _defining_files(self, module: str, name: str | None, seen: frozenset[tuple[str, str]]) -> set[str]:
        """The file for `module`, plus the files its re-export of `name` leads to."""
        if name and f"{module}.{name}" in self._modules:
            return {self._modules[f"{module}.{name}"]}
        path = self._modules.get(module)
        if path is None:
            return set()
        found = {path}
        if name and (module, name) not in seen:
            for level, source, imported, bound in self.facts[path].imports:
                if bound == name and imported:
                    origin = self._absolute(path, level, source)
                    found |= self._defining_files(origin, imported, seen | {(module, name)})
        return found

    def _targets(self, path: str) -> set[str]:
        facts = self.facts[path]
        found: set[str] = set()
        for level, module, name, _bound in facts.imports:
            target = self._absolute(path, level, module)
            linked = self._defining_files(target, name, frozenset())
            if not linked and "." not in target:  # a script or helper imported by its bare name
                linked = {p for p in self._by_name[f"{target}.py"] if p.startswith(("tests/", "scripts/"))}
            found |= linked
        for dotted in facts.dotted:
            parts = dotted.split(".")
            end = next((n for n in range(len(parts), 1, -1) if ".".join(parts[:n]) in self._modules), 0)
            if end:
                attribute = parts[end] if end < len(parts) else None
                found |= self._defining_files(".".join(parts[:end]), attribute, frozenset())
        if path.startswith((*TEST_ROOTS, "scripts/")):
            found |= self._named_files(facts.files)
        return found - {path}

    def _named_files(self, names: Iterable[str]) -> set[str]:
        found: set[str] = set()
        for name in names:
            tail = re.sub(r"^[./]+/", "", name)
            same = [p for p in self._by_name.get(tail.rsplit("/", 1)[-1], ()) if p.endswith(tail)]
            if len(same) <= _MAX_SAME_NAME:
                found.update(same)
        return found

    def importers(self) -> dict[str, set[str]]:
        backwards: dict[str, set[str]] = defaultdict(set)
        for path, targets in self.targets.items():
            for target in targets:
                backwards[target].add(path)
        for path in self.facts:
            # A folder's conftest.py applies to every test below it. tests/conftest.py is left out:
            # editing it runs everything anyway, and what it imports would select every test.
            if path.endswith("/conftest.py") and path != "tests/conftest.py":
                folder = path[: -len("conftest.py")]
                backwards[path].update(p for p in self.facts if p.startswith(folder) and is_test_file(p))
        return backwards

    def repo_readers(self) -> set[str]:
        """Test files that read the repository, directly or through a tests/ or scripts/ file."""
        helpers = {p for p, f in self.facts.items() if f.reads_repo and not p.endswith("conftest.py")}
        readers = set()
        for test in filter(is_test_file, self.facts):
            near = {t for t in self.targets[test] if t.startswith(("tests/", "scripts/"))}
            if test in helpers or near & helpers:
                readers.add(test)
        return readers


def tests_reaching(changed: str, importers: dict[str, set[str]]) -> dict[str, int]:
    """Test files that lead to `changed`, with the number of imports; tests/ files count as none."""

    def cost(path: str) -> int:
        return 0 if path.startswith(TEST_ROOTS) else 1

    best = {changed: cost(changed)}
    queue = deque([changed])
    while queue:
        path = queue.popleft()
        for importer in importers.get(path, ()):
            hops = best[path] + cost(importer)
            if hops < best.get(importer, OFFLINE_HOPS + 1):
                best[importer] = hops
                queue.append(importer)
    return {path: hops for path, hops in best.items() if is_test_file(path)}


def select(changes: dict[str, str], graph: ImportGraph, *, online: bool = False) -> Selection:
    """Pick tests for `changes`, a map of repository path to git status letter.

    With `online`, only files holding online tests count, and they must be nearer to the change.
    """
    all_tests = sorted(p for p, facts in graph.facts.items() if is_test_file(p) and (facts.online or not online))
    max_hops = ONLINE_HOPS if online else OFFLINE_HOPS

    def everything(reason: str) -> Selection:
        return Selection(True, reason, all_tests, all_tests)

    if not changes:
        return everything("no changed files found")
    importers = graph.importers()
    picked = graph.repo_readers()
    for path, status in sorted(changes.items()):
        if RUN_EVERYTHING.fullmatch(path):
            return everything(f"shared test setup changed: {path}")
        reached = tests_reaching(path, importers)
        picked.update(test for test, hops in reached.items() if hops <= max_hops)
        if DOCS.fullmatch(path) or path in OTHER_CHECKS:
            continue
        if status == "D" and not is_test_file(path):
            return everything(f"file removed: {path}")
        if status != "D" and not reached:
            return everything(f"no test leads to {path}")
    tests = sorted(picked.intersection(all_tests))
    reason = f"{len(changes)} changed file(s) lead to {len(tests)} of {len(all_tests)} test files"
    return Selection(False, reason, tests, all_tests)


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-c", "core.quotePath=false", "-C", str(repo), *args]
    return subprocess.run(command, check=True, capture_output=True, encoding="utf-8").stdout


def changed_files(repo: Path, base: str) -> dict[str, str]:
    """Files that differ between `base` and the working tree, uncommitted edits included."""
    lines = _git(repo, "diff", "--no-renames", "--name-status", base).splitlines()
    changes = {path: status[0] for status, path in (line.split("\t", 1) for line in lines)}
    for path in _git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        changes[path] = "A"
    return changes


def _facts_at(path: Path) -> Facts:
    return read_facts(path.read_text(encoding="utf-8-sig"))


def build_graph(repo: Path) -> ImportGraph:
    listed = _git(repo, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    paths = [p for p in listed if (repo / p).is_file()]
    python = [p for p in paths if p.endswith(".py")]
    with ProcessPoolExecutor() as pool:
        found = pool.map(_facts_at, [repo / p for p in python], chunksize=64)
        facts = dict(zip(python, found, strict=True))
    return ImportGraph(paths, facts)


def summary(selection: Selection) -> str:
    """Markdown for the CI run page: what runs now, and by name what does not."""
    if selection.everything:
        return f"### Every test runs\n\nReason: {selection.reason}.\n"
    left_out = sorted(set(selection.all_tests) - set(selection.tests))
    return "\n".join([
        "### Only the affected tests run on this push",
        "",
        f"{selection.reason}. The merge queue runs all of them before the change reaches main. To "
        "run them all now, start the `tests` workflow by hand on this branch.",
        "",
        f"<details><summary>{len(left_out)} test files not run on this push</summary>",
        "",
        *(f"- `{path}`" for path in left_out),
        "",
        "</details>",
        "",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base", required=True, help="compare the working tree with this commit")
    parser.add_argument("--online", action="store_true", help="pick for the graph-backed online job")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--summary", type=Path, help="append a Markdown report to this file")
    args = parser.parse_args(argv)

    base = _git(args.repo, "merge-base", args.base, "HEAD").strip()
    selection = select(changed_files(args.repo, base), build_graph(args.repo), online=args.online)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary(selection))
    print(f"select_tests: {selection.reason}", file=sys.stderr)
    print("\n".join(["everything"] if selection.everything else selection.tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
