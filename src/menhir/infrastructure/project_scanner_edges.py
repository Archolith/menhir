"""Test-edge, endpoint, and cross-project reference detection.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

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

def _detect_endpoints(root: Path, files: list[FileEntry], stack: str) -> list[EndpointEntry]:
    endpoints: list[EndpointEntry] = []

    for f in files:
        if f.role == "test" or f.role == "config":
            continue
        full = root / f.rel_path
        if not full.is_file():
            continue
        try:
            text = _read_text_for_scan(full)
        except OSError:
            continue

        # Python MCP tools: class Foo(BaseTextTool) or class Foo(BaseJsonTool) with name = "..."
        if f.rel_path.endswith(".py"):
            for m in re.finditer(r'class\s+\w+\(Base(?:Text|Json)Tool\)', text):
                # Find the name attribute
                block = text[m.start():m.start() + 500]
                nm = re.search(r'name\s*=\s*["\']([^"\']+)["\']', block)
                if nm:
                    endpoints.append(EndpointEntry(
                        name=nm.group(1), file_path=f.rel_path, kind="mcp_tool",
                    ))

            # FastAPI routes
            for m in re.finditer(r'@(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)', text):
                endpoints.append(EndpointEntry(
                    name=f"{m.group(1).upper()} {m.group(2)}", file_path=f.rel_path, kind="http_route",
                ))

        # Java Spring routes
        if f.rel_path.endswith(".java"):
            for m in re.finditer(r'@(?:Get|Post|Put|Delete|Patch|Request)Mapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)', text):
                endpoints.append(EndpointEntry(
                    name=m.group(1), file_path=f.rel_path, kind="http_route",
                ))

        # TypeScript/JS routes (Express-style)
        if f.rel_path.endswith((".ts", ".tsx", ".js", ".jsx")):
            for m in re.finditer(r'(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)', text):
                endpoints.append(EndpointEntry(
                    name=f"{m.group(1).upper()} {m.group(2)}", file_path=f.rel_path, kind="http_route",
                ))

    return endpoints


# ---------------------------------------------------------------------------
# Cross-project reference detection
# ---------------------------------------------------------------------------

def _detect_cross_project_refs(
    root: Path, files: list[FileEntry], self_name: str, unread: list[str] | None = None,
) -> list[CrossProjectRef]:
    """References to other projects. Files that could not be read are added to *unread*."""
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
    sibling_projects = _find_sibling_projects(root)
    for f in files:
        if not f.rel_path.endswith(".py"):
            continue
        full = root / f.rel_path
        try:
            if not full.is_file():
                raise FileNotFoundError(full)
            text = _read_text_for_scan(full)
        except OSError:
            missed.append(f.rel_path)
            continue
        for sibling in sibling_projects:
            mod_prefix = sibling.replace(".", "_").replace("-", "_")
            if re.search(rf"\b(?:from|import)\s+{re.escape(mod_prefix)}\b", text):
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


def _find_sibling_projects(root: Path) -> list[str]:
    """Find sibling project directories (same parent as root)."""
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
    return siblings
