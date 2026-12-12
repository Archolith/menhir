"""Gitignore matching, file-role classification, stack detection, and description reading.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
import stat
from fnmatch import fnmatch
from pathlib import Path

from menhir.infrastructure.path_containment import is_host_system_path
from menhir.infrastructure.text_io import read_text_utf8
from menhir.infrastructure.project_scanner_core import (
    ScanReadError,
    _read_text_for_scan,
    _CONFIG_EXTENSIONS,
    _CONFIG_NAMES,
    _ENTRYPOINT_NAMES,
    _STACK_SIGNALS,
)


# ---------------------------------------------------------------------------
# gitignore
# ---------------------------------------------------------------------------

def _load_gitignore(root: Path) -> list[str]:
    gi = root / ".gitignore"
    if not os.path.lexists(gi):
        return []
    try:
        regular = stat.S_ISREG(os.stat(gi).st_mode)
    except OSError as error:
        # A dangling or unreadable link to a shared .gitignore must not run the scan unfiltered.
        raise ScanReadError(f"Project scan could not examine {gi}: {error}") from error
    if not regular:
        raise ScanReadError(f"Project scan refused {gi}: not a regular file")
    # A shared .gitignore may live outside the root: only its patterns are used, never stored.
    # It is not optional, though: without it ignored files (local secrets) would be indexed.
    real = Path(os.path.realpath(gi))
    if is_host_system_path(real.parts) and not is_host_system_path(Path(os.path.realpath(root)).parts):
        raise ScanReadError(f"Project scan refused {gi}: it resolves to host system file {real}")
    try:
        text = read_text_utf8(gi)
    except OSError as error:
        raise ScanReadError(f"Project scan could not read {gi}: {error}") from error
    patterns: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _matches_gitignore(path: str | os.PathLike[str], root: Path, patterns: list[str]) -> bool:
    rel = os.path.relpath(path, root).replace("\\", "/")
    name = os.path.basename(path)
    for pat in patterns:
        # Directory-only patterns
        clean = pat.rstrip("/")

        # Root-anchored patterns (`/build/`, `/Local State`). Only the trailing slash was
        # stripped before, so a leading one survived into fnmatch and could never match a
        # repo-relative path -- silently discarding a whole class of standard gitignore
        # syntax. Anchored patterns match the repo-relative path ONLY, never a basename at
        # depth: `/Default/` must not swallow `src/pkg/Default/`.
        if clean.startswith("/"):
            anchored = clean.lstrip("/")
            if fnmatch(rel, anchored) or fnmatch(rel, anchored + "/*"):
                return True
            continue

        if fnmatch(name, clean) or fnmatch(rel, clean) or fnmatch(rel, clean + "/*"):
            return True
        if "/" in clean and fnmatch(rel, clean):
            return True
    return False


# ---------------------------------------------------------------------------
# File role classification
# ---------------------------------------------------------------------------

def _classify_file_role(rel_path: str) -> str:
    name = os.path.basename(rel_path)
    parts = rel_path.replace("\\", "/").split("/")

    # A0: bounded agent-orientation docs (Beacon v2 design, §A0). Classified
    # before entrypoint/config checks so `.agent/README.md` is a document, not
    # an entrypoint, and before the tests rule so `.agent/*` is never a test.
    if len(parts) == 2 and parts[0] == ".agent" and name in _AGENT_ORIENTATION_DOCS:
        return "document"

    # Entrypoints
    if name in _ENTRYPOINT_NAMES:
        return "entrypoint"

    # Config files
    _, ext = os.path.splitext(name)
    if name in _CONFIG_NAMES or name.startswith(".env"):
        return "config"
    if ext in _CONFIG_EXTENSIONS and _is_root_level(parts):
        return "config"

    # Test files
    if any(p in ("tests", "test", "__tests__") for p in parts):
        return "test"
    if re.match(r"^test_.*\.py$", name) or re.match(r".*_test\.py$", name):
        return "test"
    # pytest fixtures apply wherever the file sits; Go tests live beside their package.
    if name == "conftest.py" or re.match(r".*_test\.go$", name):
        return "test"
    if re.match(r".*\.test\.(ts|tsx|js|jsx)$", name):
        return "test"
    if re.match(r".*\.spec\.(ts|tsx|js|jsx)$", name):
        return "test"
    if re.match(r".*[-_]test\.(c|cc|cpp|cxx|rs)$", name) or re.match(r".*_kunit\.c$", name):
        return "test"

    return "file"


def _is_root_level(parts: list[str]) -> bool:
    return len(parts) <= 2


#: A0 (Beacon v2 design): the only `.agent/` markdown files the scanner promotes
#: to document-role entities. Orientation for any agent; contributor process docs
#: (workflows, plans, file-index, maintenance) stay out of the document set.
_AGENT_ORIENTATION_DOCS: frozenset[str] = frozenset(
    {"README.md", "architecture.md", "data_models.md", "endpoints.md", "CHANGELOG.md"}
)


def _infer_description(rel_path: str, role: str) -> str:
    name = os.path.basename(rel_path)
    if role == "entrypoint":
        return f"Entry point: {name}"
    if role == "config":
        return f"Configuration: {name}"
    if role == "test":
        return f"Test file: {name}"
    if role == "document":
        return f"Agent orientation doc: {name}"
    return ""


def _infer_dir_purpose(rel_dir: str) -> str:
    last = rel_dir.rstrip("/").split("/")[-1]
    purposes = {
        "src": "source code",
        "tests": "test suite",
        "test": "test suite",
        "services": "business logic / services",
        "infrastructure": "adapters and external integrations",
        "domain": "domain models and types",
        "mcp": "MCP server and tools",
        "config": "configuration",
        "api": "API layer",
        "web": "web frontend",
        "scripts": "utility scripts",
        "docs": "documentation",
        "migrations": "database migrations",
        "templates": "templates",
        "static": "static assets",
        "explorer": "explorer UI",
    }
    return purposes.get(last, "")


# ---------------------------------------------------------------------------
# Stack detection
# ---------------------------------------------------------------------------

def _detect_stack(root: Path) -> str:
    for filename, stack in _STACK_SIGNALS:
        if (root / filename).exists():
            return stack
    return "unknown"


# ---------------------------------------------------------------------------
# Description reading
# ---------------------------------------------------------------------------

def _read_project_description(root: Path) -> str:
    # Try .agent/README.md first
    agent_readme = root / ".agent" / "README.md"
    if agent_readme.is_file():
        try:
            text = _read_text_for_scan(agent_readme)[:1000]
            # Extract first meaningful paragraph
            return _first_paragraph(text)
        except OSError:
            pass

    # Fall back to CLAUDE.md, then the project's own README.md: a repository without the
    # agent-doc conventions still describes itself there (Beacon evidence refuses an empty one).
    for name in ("CLAUDE.md", "README.md"):
        path = root / name
        if path.is_file():
            try:
                description = _first_paragraph(_read_text_for_scan(path)[:1000])
            except OSError:
                continue
            if description:
                return description

    return ""


def _first_paragraph(text: str) -> str:
    lines: list[str] = []
    in_content = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            if in_content:
                break
            continue
        if stripped.startswith("#"):
            if in_content:
                break
            continue
        in_content = True
        lines.append(stripped)
    result = " ".join(lines)
    return result[:500] if len(result) > 500 else result
