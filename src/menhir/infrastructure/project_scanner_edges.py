"""Test-edge, endpoint, and cross-project reference detection.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from menhir.infrastructure.project_scanner_core import (
    _read_text_for_scan,
    FileEntry,
    ImportEdge,
    TestEdge,
    EndpointEntry,
    CrossProjectRef,
    _KNOWN_PORTS,
)
from menhir.infrastructure.scan_memory import ScanMemory


# ---------------------------------------------------------------------------
# Test edge detection
# ---------------------------------------------------------------------------

def _detect_test_edges(
    files: list[FileEntry], imports: list[ImportEdge] | None = None
) -> list[TestEdge]:
    """Link each test to the source its name points at.

    Several files can share a basename (`utils.py`, `models.py`), so the candidate is ranked,
    not taken first (#681): one the test imports, then the one sharing the most trailing
    directory names with the test (`tests/cli/test_up.py` -> `src/pkg/cli/up.py`), then the
    shortest path.
    """
    test_files = [f for f in files if f.role == "test"]
    source_files = {f.rel_path: f for f in files if f.role not in ("test", "config")}
    imported: dict[str, set[str]] = {}
    for e in imports or []:
        imported.setdefault(e.source_path, set()).add(e.target_path)

    basename_index: dict[str, list[str]] = {}
    for rp in source_files:
        basename_index.setdefault(os.path.basename(rp), []).append(rp)

    def best(test_path: str, candidates: list[str]) -> str:
        test_dirs = [d for d in test_path.split("/")[:-1] if d not in ("tests", "test", "__tests__")]
        used = imported.get(test_path, set())

        def rank(c: str) -> tuple[int, int, int, str]:
            src_dirs = c.split("/")[:-1]
            shared = 0
            for x, y in zip(reversed(test_dirs), reversed(src_dirs), strict=False):
                if x != y:
                    break
                shared += 1
            return (1 if c in used else 0, shared, -len(c), c)

        return max(candidates, key=rank)

    edges: list[TestEdge] = []
    for tf in test_files:
        name = os.path.basename(tf.rel_path)
        targets: list[str] = []
        m = re.match(r"^test_(.+\.py)$", name)
        if m:
            targets = [m.group(1)]
        else:
            m = re.match(r"^(.+)_test\.py$", name)
            if m:
                targets = [m.group(1) + ".py"]
            else:
                m = re.match(r"^(.+)\.(test|spec)\.(ts|tsx|js|jsx)$", name)
                if m:
                    targets = [f"{m.group(1)}.{ext}" for ext in (m.group(3), "tsx", "ts", "js", "jsx")]
        for target_name in targets:
            candidates = basename_index.get(target_name, [])
            if candidates:
                edges.append(TestEdge(test_path=tf.rel_path, source_path=best(tf.rel_path, candidates)))
                break

    return edges


# ---------------------------------------------------------------------------
# Endpoint detection
# ---------------------------------------------------------------------------

def _detect_endpoints(
    root: Path, files: list[FileEntry], stack: str, memory: ScanMemory | None = None
) -> list[EndpointEntry]:
    memory = memory or ScanMemory()
    endpoints: list[EndpointEntry] = []
    for f in files:
        if f.role in ("test", "config") or not f.rel_path.endswith((".py", ".java", ".ts", ".tsx", ".js", ".jsx")):
            continue
        full = root / f.rel_path
        try:
            endpoints += memory.recall(
                "endpoints", f.rel_path, lambda path=f.rel_path, full=full: _file_endpoints(path, _read_text_for_scan(full))
            )
        except OSError:
            continue
    return endpoints


def _tool_name(node: ast.ClassDef) -> str | None:
    """Only literal class attributes belong to the tool, never nearby examples."""
    for stmt in reversed(node.body):
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            continue
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if any(isinstance(t, ast.Name) and t.id == "name" for t in targets):
            value = stmt.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                name = value.value.strip()
                return name if name and name != "..." else None
            return None
    return None


def _mcp_endpoints(rel_path: str, text: str) -> list[EndpointEntry]:
    if "BaseTextTool" not in text and "BaseJsonTool" not in text:
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    endpoints = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        if any(isinstance(b, ast.Name) and b.id in {"BaseTextTool", "BaseJsonTool"} for b in node.bases):
            if name := _tool_name(node):
                endpoints.append(EndpointEntry(name=name, file_path=rel_path, kind="mcp_tool"))
    return endpoints


def _file_endpoints(rel_path: str, text: str) -> list[EndpointEntry]:
    endpoints: list[EndpointEntry] = []

    if rel_path.endswith(".py"):
        endpoints.extend(_mcp_endpoints(rel_path, text))

        # FastAPI routes
        for m in re.finditer(r'@(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)', text):
            endpoints.append(EndpointEntry(
                name=f"{m.group(1).upper()} {m.group(2)}", file_path=rel_path, kind="http_route",
            ))

    # Java Spring routes
    if rel_path.endswith(".java"):
        last_body_end = 0
        for m in _SPRING_MAPPING_START_RE.finditer(text):
            # Annotation text inside a previously matched body is not a mapping.
            if m.start() < last_body_end:
                continue
            end = m.end() + 2000
            # No closing parenthesis in reach: nothing to read, and matching the body
            # anyway would rescan the window for every unclosed annotation.
            if text.find(")", m.end(), end) == -1:
                continue
            body_match = _SPRING_MAPPING_BODY_RE.match(text, m.end(), end)
            if body_match is None:
                continue
            last_body_end = body_match.end()
            annotation = m.group(1)
            body = body_match.group()[:-1]
            path = _spring_path(body)
            if path is None:
                continue
            if annotation == "Request":
                names = [f"{method} {path}" for method in _spring_methods(body)] or [path]
            else:
                names = [f"{annotation.upper()} {path}"]
            for name in names:
                endpoints.append(EndpointEntry(
                    name=name, file_path=rel_path, kind="http_route",
                ))

    # TypeScript/JS routes (Express-style)
    if rel_path.endswith((".ts", ".tsx", ".js", ".jsx")):
        for m in re.finditer(r'(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)', text):
            endpoints.append(EndpointEntry(
                name=f"{m.group(1).upper()} {m.group(2)}", file_path=rel_path, kind="http_route",
            ))

    return endpoints


# Spring annotation regexes. A start regex finds each mapping annotation and a separate
# body regex reads its arguments up to the closing parenthesis, so multi-line bodies
# work. A `)` inside a double-quoted string is a path character (e.g. "/{id:(a|b)}"),
# not the end of the body, so the body reads quoted strings as units — which also reads
# paths containing escaped backslashes such as "/{n:\d+}" unchanged. The two
# alternatives are disjoint by first character, so the outer star has no ambiguous split
# to backtrack over. Each attribute is then read with a separate linear regex. The
# caller's 2000-character window and its `)` lookahead keep a file full of unclosed
# annotations from scanning in quadratic time.
_SPRING_MAPPING_START_RE = re.compile(r"@(Get|Post|Put|Delete|Patch|Request)Mapping\(")
_SPRING_MAPPING_BODY_RE = re.compile(r'(?:[^")]|"(?:[^"\\\n]|\\.)*")*\)')
_SPRING_POSITIONAL_PATH_RE = re.compile(r"\s*(?:\{\s*)?[\"']([^\"']+)[\"']")
_SPRING_NAMED_PATH_RE = re.compile(
    r"(?:^|[,{\s])(?:value|path)\s*=\s*(?:\{\s*)?[\"']([^\"']+)[\"']"
)
_SPRING_METHOD_LIST_RE = re.compile(r"(?:^|[,{\s])method\s*=\s*\{([^}]*)\}")
_SPRING_METHOD_SINGLE_RE = re.compile(
    r"(?:^|[,{\s])method\s*=\s*([A-Za-z_]\w*(?:\.\w+)*)"
)
_SPRING_METHOD_NAME_RE = re.compile(
    r"^(?:[A-Za-z_]\w*\.)*(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|TRACE)$"
)


def _spring_path(body: str) -> str | None:
    """The route path of a Spring mapping body, positional or ``value``/``path`` named."""
    m = _SPRING_POSITIONAL_PATH_RE.match(body)
    if m:
        return m.group(1)
    m = _SPRING_NAMED_PATH_RE.search(body)
    return m.group(1) if m else None


def _spring_methods(body: str) -> list[str]:
    """HTTP methods named by ``method=`` (single, static-import or ``{..}`` list)."""
    tokens: list[str] = []
    for m in _SPRING_METHOD_LIST_RE.finditer(body):
        tokens.extend(m.group(1).split(","))
    for m in _SPRING_METHOD_SINGLE_RE.finditer(body):
        tokens.append(m.group(1))
    methods: list[str] = []
    for token in tokens:
        nm = _SPRING_METHOD_NAME_RE.match(token.strip())
        if nm and nm.group(1) not in methods:
            methods.append(nm.group(1))
    return methods


# ---------------------------------------------------------------------------
# Cross-project reference detection
# ---------------------------------------------------------------------------

def _detect_cross_project_refs(
    root: Path, files: list[FileEntry], self_name: str, unread: list[str] | None = None,
    memory: ScanMemory | None = None,
) -> list[CrossProjectRef]:
    """References to other projects. Files that could not be read are added to *unread*."""
    memory = memory or ScanMemory()
    missed = unread if unread is not None else []
    refs: list[CrossProjectRef] = []
    seen: set[tuple[str, str]] = set()

    def _add(target: str, mechanism: str, evidence: str) -> None:
        if target == self_name:
            return
        key = (target, mechanism)
        if key not in seen:
            seen.add(key)
            refs.append(CrossProjectRef(target_project=target, mechanism=mechanism, evidence=evidence))

    # Check .env files for port references
    for f in files:
        if not os.path.basename(f.rel_path).startswith(".env"):
            continue
        full = root / f.rel_path
        try:
            if not full.is_file():
                raise FileNotFoundError(full)
            text = _read_text_for_scan(full)
        except OSError:
            missed.append(f.rel_path)
            continue
        for port, proj in _KNOWN_PORTS.items():
            if port in text:
                _add(proj, "http", f"port {port} referenced in {f.rel_path}")

    # Check Python imports for sibling project references
    prefixes = [(sibling, sibling.replace(".", "_").replace("-", "_")) for sibling in _find_sibling_projects(root)]
    for f in files:
        if not f.rel_path.endswith(".py"):
            continue
        try:
            words = memory.recall("imported words", f.rel_path, lambda path=f.rel_path: _imported_words(root / path))
        except OSError:
            missed.append(f.rel_path)
            continue
        for sibling, mod_prefix in prefixes:
            if mod_prefix in words:
                _add(sibling, "import", f"import {mod_prefix} in {f.rel_path}")

    # Check for shared DB references (NEO4J_*, POSTGRES_* in env)
    for f in files:
        if not os.path.basename(f.rel_path).startswith(".env"):
            continue
        full = root / f.rel_path
        try:
            if not full.is_file():
                raise FileNotFoundError(full)
            text = _read_text_for_scan(full)
        except OSError:
            missed.append(f.rel_path)
            continue
        if "NEO4J_" in text or "POSTGRES_" in text:
            # This project uses a shared DB — mark as shared_db with unknown targets
            # (other projects with the same env vars will also be detected)
            pass  # Cross-project DB sharing is detected per-pair in Phase 1

    return refs


def _imported_words(full: Path) -> frozenset[str]:
    """Every word after `from` or `import`, in code or not."""
    if not full.is_file():
        raise FileNotFoundError(full)
    return frozenset(re.findall(r"\b(?:from|import)\s+(?=(\w+))", _read_text_for_scan(full)))


def _find_sibling_projects(root: Path) -> list[str]:
    """Find sibling project directories (same parent as root), in a fixed order.

    They reach the project's narrative, whose text decides whether an episode is a repeat.
    """
    parent = root.parent
    siblings: list[str] = []
    if not parent.is_dir():
        return siblings
    try:
        for entry in parent.iterdir():
            if entry.is_dir() and entry != root and not entry.name.startswith("."):
                siblings.append(entry.name)
    except OSError:
        pass
    return sorted(siblings)
