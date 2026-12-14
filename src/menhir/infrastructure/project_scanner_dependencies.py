"""Dependency parsing and stack-root detection.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from menhir.infrastructure.project_scanner_core import (
    ScanReadError,
    _read_text_for_scan,
    FileEntry,
    _STACK_SIGNALS,
)


# ---------------------------------------------------------------------------
# Dependency parsing
# ---------------------------------------------------------------------------

def _parse_dependencies(root: Path, stack: str) -> list[str]:
    if stack == "python":
        return _parse_python_deps(root)
    if stack in ("typescript", "javascript"):
        return _parse_node_deps(root)
    if stack in ("java", "kotlin"):
        return _parse_gradle_deps(root)
    return []


def _parse_python_deps(root: Path) -> list[str]:
    # Try pyproject.toml first
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = _read_text_for_scan(pyproject)
            deps: list[str] = []

            # Strategy 1: PEP 621 inline list — dependencies = ["pkg>=1.0", ...]
            # Collect everything between `dependencies = [` and the closing `]`
            in_inline_deps = False
            for line in text.splitlines():
                stripped = line.strip()
                if re.match(r"^dependencies\s*=\s*\[", stripped):
                    in_inline_deps = True
                    # May have items on the same line
                    for m in re.finditer(r'"([a-zA-Z0-9_][a-zA-Z0-9_.+-]*)', stripped):
                        deps.append(re.split(r"[>=<!\[;,\s]", m.group(1))[0])
                    if "]" in stripped.split("[", 1)[-1]:
                        in_inline_deps = False
                    continue
                if in_inline_deps:
                    if "]" in stripped:
                        # Last line of the list — parse items before ]
                        for m in re.finditer(r'"([a-zA-Z0-9_][a-zA-Z0-9_.+-]*)', stripped):
                            deps.append(re.split(r"[>=<!\[;,\s]", m.group(1))[0])
                        in_inline_deps = False
                        continue
                    m = re.match(r'^"([a-zA-Z0-9_][a-zA-Z0-9_.+-]*)', stripped)
                    if m:
                        deps.append(re.split(r"[>=<!\[;,\s]", m.group(1))[0])

            # Strategy 2: section-based — [project.dependencies] or [dependency-groups]
            if not deps:
                in_section = False
                for line in text.splitlines():
                    if re.match(r"^\[.*dependencies.*\]", line, re.IGNORECASE):
                        in_section = True
                        continue
                    if in_section and line.startswith("["):
                        break
                    if in_section:
                        m = re.match(r'^"?([a-zA-Z0-9_-]+)', line.strip())
                        if m:
                            deps.append(m.group(1))

            if deps:
                return deps
        except OSError:
            pass

    # Fall back to requirements.txt
    reqs = root / "requirements.txt"
    if reqs.is_file():
        try:
            deps = []
            for line in _read_text_for_scan(reqs).splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("-"):
                    continue
                m = re.match(r"^([a-zA-Z0-9_-]+)", line)
                if m:
                    deps.append(m.group(1))
            return deps
        except OSError:
            pass
    return []


def _parse_node_deps(root: Path) -> list[str]:
    pkg = root / "package.json"
    if not pkg.is_file():
        return []
    try:
        import json
        data = json.loads(_read_text_for_scan(pkg))
        deps: list[str] = []
        for key in ("dependencies", "devDependencies"):
            section = data.get(key, {})
            if isinstance(section, dict):
                deps.extend(section.keys())
        return deps
    except (OSError, json.JSONDecodeError):
        return []


def _parse_gradle_deps(root: Path) -> list[str]:
    for name in ("build.gradle", "build.gradle.kts"):
        gf = root / name
        if not gf.is_file():
            continue
        try:
            text = _read_text_for_scan(gf)
            deps: list[str] = []
            for m in re.finditer(r"""(?:implementation|api|compileOnly|runtimeOnly)\s*[\('"]\s*([^'")\s]+)""", text):
                deps.append(m.group(1).split(":")[0] if ":" in m.group(1) else m.group(1))
            return deps
        except OSError:
            pass
    return []


#: Language family per stack-signal file, and per source extension (#681). A test runs under
#: the nearest stack root of ITS OWN family: a `.test.ts` beside a root `pyproject.toml` is not
#: a pytest file.
_SIGNAL_FAMILY: dict[str, str] = {
    "pyproject.toml": "py",
    "setup.py": "py",
    "requirements.txt": "py",
    "package.json": "js",
    "build.gradle": "jvm",
    "build.gradle.kts": "jvm",
    "pom.xml": "jvm",
    "Cargo.toml": "rust",
    "go.mod": "go",
}
_EXTENSION_FAMILY: dict[str, str] = {
    ".py": "py",
    ".ts": "js", ".tsx": "js", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".java": "jvm", ".kt": "jvm", ".kts": "jvm", ".groovy": "jvm", ".scala": "jvm",
    ".rs": "rust",
    ".go": "go",
}
#: Runner per stack-signal file. A runner that takes file arguments is followed by the
#: selected files; the others run their stack root's suite (see structure_queries).
_SIGNAL_TEST_RUNNERS: dict[str, str] = {
    "pyproject.toml": "pytest",
    "setup.py": "pytest",
    "requirements.txt": "pytest",
    "build.gradle": "./gradlew test",
    "build.gradle.kts": "./gradlew test",
    "Cargo.toml": "cargo test",
    "go.mod": "go test",
    "pom.xml": "mvn test",
}
#: Runner when no stack root of the file's family exists: run from the repository root.
#: Only pytest runs without a manifest; `npm test` / `go test` / `cargo test` need theirs, so a
#: stray `.js` file in a repo with no `package.json` gets no command rather than a wrong one.
_FAMILY_FALLBACK_RUNNERS: dict[str, str] = {
    "py": "pytest",
}


#: Signals that name a project only outside a Python package (see `_detect_stack_roots`).
_WEAK_PACKAGE_SIGNALS = frozenset({"setup.py", "requirements.txt"})


@dataclass(frozen=True)
class StackRoot:
    """A directory carrying a stack signal: the nearest one above a file sets its stack."""

    rel_dir: str  # "." for the repository root
    stack: str
    signal: str  # the signal filename that decided it


def _detect_stack_roots(root: Path, rel_dirs: set[str] | list[str]) -> dict[str, list[StackRoot]]:
    """Stack per directory (#681): every scanned directory with signal files is a stack root.

    A directory can hold several (a Python service with a `package.json` for its tooling); each
    is kept, so a file finds the root of its own language.
    """
    roots: dict[str, list[StackRoot]] = {}
    for rel_dir in sorted({".", *rel_dirs}):
        base = root if rel_dir == "." else root / rel_dir
        in_package = rel_dir != "." and (base / "__init__.py").is_file()
        for filename, stack in _STACK_SIGNALS:
            # Inside a Python package, `setup.py` / `requirements.txt` are modules or data
            # (`menhir/cli/setup.py` is the setup COMMAND), not a project manifest.
            if in_package and filename in _WEAK_PACKAGE_SIGNALS:
                continue
            if (base / filename).is_file():
                found = roots.setdefault(rel_dir, [])
                if all(_SIGNAL_FAMILY[r.signal] != _SIGNAL_FAMILY[filename] for r in found):
                    found.append(StackRoot(rel_dir, stack, filename))
    return roots


def _file_family(rel_path: str) -> str | None:
    return _EXTENSION_FAMILY.get(os.path.splitext(rel_path)[1].lower())


def _stack_root_for(
    rel_path: str, roots: dict[str, list[StackRoot]], family: str | None = None
) -> StackRoot | None:
    """The nearest stack root above *rel_path* (of *family*, when given), or None."""
    parts = rel_path.split("/")[:-1]
    while True:
        key = "/".join(parts) if parts else "."
        for found in roots.get(key, ()):
            if family is None or _SIGNAL_FAMILY[found.signal] == family:
                return found
        if not parts:
            return None
        parts.pop()


#: Every runner `_js_test_runner` can return: vitest, jest, then the npm fallback.
_JS_TEST_RUNNERS: tuple[str, ...] = ("npx vitest run", "npx jest", "npm test --")
#: The runner shapes `_gradle_command` builds: `./gradlew :a:b:test` (directory names as
#: project path segments), `./gradlew test`, and the wrapper-less `gradle test`.
GRADLE_RUNNER_PATTERN = re.compile(r"\./gradlew (?::[A-Za-z0-9_.-]+)+:test|\./gradlew test|gradle test")


def _js_test_runner(package_json: Path) -> str:
    """vitest or jest from the package's declared deps; `npm test` when it says neither.

    Read through the scan reader so the containment check applies: a `package.json` that is a
    link out of the project is not read, and the runner degrades rather than the scan failing.
    """
    try:
        data = json.loads(_read_text_for_scan(package_json))
    except (OSError, ScanReadError, ValueError):
        return _JS_TEST_RUNNERS[2]
    deps: dict[str, object] = {}
    for key in ("devDependencies", "dependencies"):
        section = data.get(key) if isinstance(data, dict) else None
        if isinstance(section, dict):
            deps.update(section)
    if "vitest" in deps:
        return _JS_TEST_RUNNERS[0]
    if "jest" in deps:
        return _JS_TEST_RUNNERS[1]
    return _JS_TEST_RUNNERS[2]


def _stamp_stacks(root: Path, files: list[FileEntry], roots: dict[str, list[StackRoot]]) -> None:
    """Record, per file, the stack root of its own language and the test runner there.

    Every file is stamped, not only tests: a change with no selected tests still needs its
    stack's suite command.
    """
    js_runners: dict[str, str] = {}
    for f in files:
        family = _file_family(f.rel_path)
        sr = _stack_root_for(f.rel_path, roots, family) if family else None
        if sr is None and family is None:
            sr = _stack_root_for(f.rel_path, roots)
        if sr is None:
            f.stack_root = "." if family in _FAMILY_FALLBACK_RUNNERS else ""
            f.test_runner = _FAMILY_FALLBACK_RUNNERS.get(family or "", "")
            continue
        f.stack_root = sr.rel_dir
        if sr.signal == "package.json":
            if sr.rel_dir not in js_runners:
                base = root if sr.rel_dir == "." else root / sr.rel_dir
                js_runners[sr.rel_dir] = _js_test_runner(base / "package.json")
            f.test_runner = js_runners[sr.rel_dir]
        elif sr.signal in ("build.gradle", "build.gradle.kts"):
            f.stack_root, f.test_runner = _gradle_command(root, sr.rel_dir)
        else:
            f.test_runner = _SIGNAL_TEST_RUNNERS.get(sr.signal, "")


def _gradle_command(root: Path, rel_dir: str) -> tuple[str, str]:
    """(directory to run from, task) for a Gradle (sub-)project.

    The wrapper lives at the build root, not in each sub-project: run `./gradlew :a:b:test`
    from the nearest ancestor holding `gradlew`, or plain `gradle test` where there is none.
    """
    parts = [] if rel_dir == "." else rel_dir.split("/")
    for i in range(len(parts), -1, -1):
        base = root.joinpath(*parts[:i]) if i else root
        if (base / "gradlew").is_file():
            wrapper_dir = "/".join(parts[:i]) or "."
            sub = parts[i:]
            return wrapper_dir, ("./gradlew " + (":" + ":".join(sub) + ":test" if sub else "test"))
    return rel_dir, "gradle test"
