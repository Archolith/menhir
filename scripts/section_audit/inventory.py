"""Git-backed inventory for the permanent section audits (P1).

The inventory is the denominator for ownership: tracked regular Python files
under ``src/menhir/``. It is read from Git only -- the working tree index for a
local run, or the tree/blob objects of a pinned ``--ref`` commit -- and never
by importing the code under review. Untracked Python files found under
``src/menhir/`` on a local run are reported separately and never enter the
denominator until they are staged.

JSON produced from an inventory is deterministic: every list is sorted, keys
are sorted by the CLI encoder, and no host-specific path is included.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

SOURCE_PREFIX = "src/menhir/"
SCRIPTS_PREFIX = "scripts/"
TESTS_PREFIX = "tests/"
WORKFLOW_PREFIXES = (".github/workflows/", ".forgejo/workflows/")
SYMLINK_MODE = "120000"
REGULAR_MODES = frozenset({"100644", "100755"})


class GitEvidenceError(Exception):
    """Git evidence needed for a pinned or local read is unavailable (exit 2)."""


@dataclass(frozen=True)
class Inventory:
    """One tracked-file snapshot plus the repository root it came from."""

    root: Path
    ref: str | None
    tracked: dict[str, str]
    untracked_source_candidates: tuple[str, ...] = ()
    blobs: dict[str, str] = field(default_factory=dict)

    def source_python(self) -> list[str]:
        return sorted(
            path
            for path in self.tracked
            if path.startswith(SOURCE_PREFIX)
            and path.endswith(".py")
            and self.tracked[path] in REGULAR_MODES
        )

    def package_initializers(self) -> list[str]:
        return [path for path in self.source_python() if path.endswith("/__init__.py")]

    def category_paths(self, prefix: str, suffix: str | None = None) -> list[str]:
        return sorted(
            path
            for path in self.tracked
            if path.startswith(prefix)
            and self.tracked[path] in REGULAR_MODES
            and (suffix is None or path.endswith(suffix))
        )

    def workflow_files(self) -> list[str]:
        return sorted(
            path
            for path in self.tracked
            if any(path.startswith(prefix) for prefix in WORKFLOW_PREFIXES)
        )

    def category_counts(self) -> dict[str, int]:
        source = self.source_python()
        initializers = self.package_initializers()
        return {
            "package_initializers": len(initializers),
            "scripts_python": len(self.category_paths(SCRIPTS_PREFIX, ".py")),
            "source_non_python": len(self.category_paths(SOURCE_PREFIX)) - len(source),
            "source_python": len(source),
            "source_python_non_initializer": len(source) - len(initializers),
            "tests_python": len(self.category_paths(TESTS_PREFIX, ".py")),
            "tracked_total": len(self.tracked),
            "workflow_files": len(self.workflow_files()),
        }

    def payload(self) -> dict[str, object]:
        return {
            "counts": self.category_counts(),
            "package_initializers": self.package_initializers(),
            "ref": self.ref,
            "source_non_python": [
                path
                for path in self.category_paths(SOURCE_PREFIX)
                if not path.endswith(".py")
            ],
            "source_python": self.source_python(),
            "symlinked_tracked": sorted(
                path for path, mode in self.tracked.items() if mode == SYMLINK_MODE
            ),
            "tracked_total": len(self.tracked),
            "untracked_source_candidates": list(self.untracked_source_candidates),
            "workflow_files": self.workflow_files(),
        }


def _git_bytes(root: Path, args: list[str]) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False
        )
    except OSError as exc:
        raise GitEvidenceError(f"cannot run git: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitEvidenceError(f"git {' '.join(args)} failed: {detail or 'no stderr'}")
    return result.stdout


def resolve_root(root: Path) -> Path:
    out = _git_bytes(root, ["rev-parse", "--show-toplevel"])
    top = out.decode("utf-8", errors="replace").strip()
    if not top:
        raise GitEvidenceError(f"cannot resolve repository root for {root}")
    return Path(top)


def resolve_ref(root: Path, ref: str) -> str:
    out = _git_bytes(root, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    sha = out.decode("utf-8", errors="replace").strip()
    if not sha:
        raise GitEvidenceError(f"cannot resolve ref {ref!r}")
    return sha


def try_resolve_ref(root: Path, ref: str) -> str | None:
    try:
        return resolve_ref(root, ref)
    except GitEvidenceError:
        return None


def is_shallow_repository(root: Path) -> bool:
    try:
        out = _git_bytes(root, ["rev-parse", "--is-shallow-repository"])
    except GitEvidenceError:
        return False
    return out.decode("utf-8", errors="replace").strip() == "true"


def _parse_ls_tree(data: bytes) -> tuple[dict[str, str], dict[str, str]]:
    modes: dict[str, str] = {}
    blobs: dict[str, str] = {}
    for record in data.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < 1:
            continue
        path = raw_path.decode("utf-8", errors="surrogateescape")
        modes[path] = parts[0]
        if len(parts) >= 3:
            blobs[path] = parts[2]
    return dict(sorted(modes.items())), dict(sorted(blobs.items()))


def _parse_ls_files(data: bytes) -> tuple[dict[str, str], dict[str, str]]:
    modes: dict[str, str] = {}
    blobs: dict[str, str] = {}
    for record in data.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        parts = meta.decode("utf-8", errors="replace").split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        modes[path] = parts[0] if parts else "100644"
        if len(parts) >= 2:
            blobs[path] = parts[1]
    return dict(sorted(modes.items())), dict(sorted(blobs.items()))


def _untracked_source_candidates(root: Path, tracked: dict[str, str]) -> tuple[str, ...]:
    # --exclude-standard honours .gitignore, so ignored scratch files are not
    # reported as untracked source candidates.
    data = _git_bytes(
        root,
        ["ls-files", "--others", "--exclude-standard", "-z", "--full-name", "--", SOURCE_PREFIX],
    )
    return tuple(
        sorted(
            path
            for path in data.decode("utf-8", errors="surrogateescape").split("\0")
            if path.endswith(".py") and path not in tracked
        )
    )


def build_inventory(root: Path, ref: str | None = None) -> Inventory:
    """Build the tracked inventory for a working tree or a pinned commit."""
    resolved = resolve_root(root)
    if ref is not None:
        sha = resolve_ref(resolved, ref)
        tracked, blobs = _parse_ls_tree(_git_bytes(resolved, ["ls-tree", "-r", "-z", sha]))
        return Inventory(root=resolved, ref=sha, tracked=tracked, blobs=blobs)
    tracked, blobs = _parse_ls_files(_git_bytes(resolved, ["ls-files", "-s", "-z"]))
    return Inventory(
        root=resolved,
        ref=None,
        tracked=tracked,
        untracked_source_candidates=_untracked_source_candidates(resolved, tracked),
        blobs=blobs,
    )


_BLOB_CACHE: dict[tuple[str, str], bytes] = {}


def _parse_cat_file_batch(data: bytes) -> dict[str, bytes]:
    """Parse ``git cat-file --batch`` output by each header's byte size."""
    found: dict[str, bytes] = {}
    pos = 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            break
        fields = data[pos:end].split()
        pos = end + 1
        if len(fields) == 3 and fields[2].isdigit():
            size = int(fields[2])
            if pos + size > len(data):
                break
            if fields[1] == b"blob":
                found[fields[0].decode("ascii", errors="replace")] = data[pos : pos + size]
            # Skip every object's body, or a commit message could pose as a blob header.
            pos += size + 1  # the content is followed by one newline
    return found


def prefetch_tracked(inventory: Inventory, paths: Iterable[str]) -> None:
    """Read the pinned blobs of ``paths`` with one ``git cat-file --batch`` call.

    Best effort: a git failure or a missing or non-blob object leaves the blob
    uncached, and the later single read reports the error. A working-tree
    inventory is never cached.
    """
    if inventory.ref is None:
        return
    root = str(inventory.root)
    wanted = {
        oid
        for path in paths
        if (oid := inventory.blobs.get(path)) is not None and (root, oid) not in _BLOB_CACHE
    }
    if not wanted:
        return
    try:
        result = subprocess.run(
            ["git", "-C", root, "cat-file", "--batch"],
            input="".join(f"{oid}\n" for oid in sorted(wanted)).encode("ascii"),
            capture_output=True,
            check=False,
        )
    except OSError:
        return
    if result.returncode != 0:
        return
    for oid, content in _parse_cat_file_batch(result.stdout).items():
        if oid in wanted:
            _BLOB_CACHE[(root, oid)] = content


def read_tracked_text(inventory: Inventory, rel_path: str) -> str:
    """Read one tracked file from the pinned tree or the working tree."""
    if inventory.ref is not None:
        oid = inventory.blobs.get(rel_path)
        cached = _BLOB_CACHE.get((str(inventory.root), oid)) if oid is not None else None
        data = (
            cached
            if cached is not None
            else _git_bytes(inventory.root, ["cat-file", "-p", f"{inventory.ref}:{rel_path}"])
        )
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitEvidenceError(f"{rel_path} at {inventory.ref} is not UTF-8: {exc}") from exc
    full = inventory.root / Path(rel_path)
    try:
        return full.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GitEvidenceError(f"cannot read tracked file {rel_path}: {exc}") from exc
