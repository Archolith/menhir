"""Which tracked files `menhir sync` may send: what the scanner reads, plus what the project lists.

Issue #814. The archive used to carry every tracked file a name rule did not refuse, so a sync
was only as safe as the list of secret names was complete, and every review of that list found
another way a credential is stored. The default is now an allowlist instead.

**The default is what the structure scanner reads.** The server builds the structure graph from
source files, dependency and build manifests and README-style descriptions. Other files -- config,
data, fixtures, docs -- add file rows to that graph and nothing else, and they are where most
credentials live. So by default they stay on the machine and are declared in the manifest as
``not_selected``, which a snapshot treats as an omission, never as a deletion.

**The project adds to it with `.menhir-sync`.** One pattern per line at the repository root:

* ``*.yaml`` (no ``/``) matches that name in any directory;
* ``config/app.yaml`` or ``deploy/*.json`` (with ``/``) matches the path from the root;
* ``docs/`` (a trailing ``/``) matches everything under that directory.

Blank lines and lines starting with ``#`` are ignored. A listed file is still checked for secret
names and contents and refused like any other; listing it widens what may be sent, never what may
be sent unchecked. There is no way to remove a default file here: `.gitignore` already does that.

`--allow-path` also puts its path in scope, because naming a path is asking to send it.
"""

from __future__ import annotations

import fnmatch
import posixpath
from dataclasses import dataclass, field
from pathlib import Path

from menhir.infrastructure.polyglot_treesitter_core import EXT_TO_LANG
from menhir.infrastructure.project_scanner_core import _MANIFEST_PATTERN, _STACK_SIGNALS

__all__ = [
    "SYNC_LIST_NAME",
    "SyncListError",
    "SyncScope",
    "scanner_reads",
]

#: The project's own list, at the repository root.
SYNC_LIST_NAME = ".menhir-sync"
#: Bounds on the list, so a hostile or generated file cannot make every path check expensive.
MAX_SYNC_LIST_BYTES = 64 * 1024
MAX_SYNC_LIST_PATTERNS = 1000

#: Files the scanner parses for symbols, imports and routes.
_SOURCE_SUFFIXES = frozenset({".py", *EXT_TO_LANG})
#: Build and dependency manifests: read for dependencies and test runners, or their presence
#: decides the stack, so leaving one out would change the graph.
_MANIFEST_NAMES = frozenset(
    {name for name, _stack in _STACK_SIGNALS} | {"package.json", "pyproject.toml", "setup.cfg"}
)
#: Where the scanner reads a project's description, and the ignore files its walk mode reads.
_DESCRIPTION_NAMES = frozenset({"claude.md", "agents.md"})
_ALWAYS_NAMES = frozenset({".gitignore", SYNC_LIST_NAME})


class SyncListError(ValueError):
    """`.menhir-sync` could not be used. The message names the problem, never file contents."""


def scanner_reads(path: str) -> bool:
    """True when the structure scanner reads *path*, so the default sync sends it."""
    basename = posixpath.basename(path)
    lowered = basename.lower()
    if basename in _ALWAYS_NAMES or basename in _MANIFEST_NAMES:
        return True
    if _MANIFEST_PATTERN.match(basename):
        return True
    if lowered.startswith("readme") or lowered in _DESCRIPTION_NAMES:
        return True
    return posixpath.splitext(lowered)[1] in _SOURCE_SUFFIXES


def _matches(pattern: str, path: str) -> bool:
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if "/" in pattern:
        return fnmatch.fnmatchcase(path, pattern)
    return fnmatch.fnmatchcase(posixpath.basename(path), pattern)


@dataclass(frozen=True)
class SyncScope:
    """The default set plus the project's listed patterns."""

    patterns: tuple[str, ...] = ()
    #: Send every file a policy rule does not stop: the behaviour before #814, kept for callers
    #: that test enumeration rather than scope.
    everything: bool = False
    _cache: dict[str, bool] = field(default_factory=dict, compare=False, repr=False)

    def includes(self, path: str) -> bool:
        if self.everything:
            return True
        cached = self._cache.get(path)
        if cached is None:
            cached = scanner_reads(path) or any(_matches(p, path) for p in self.patterns)
            self._cache[path] = cached
        return cached

    @classmethod
    def load(cls, repo_root: Path) -> SyncScope:
        """Read `.menhir-sync` from the working tree, or the default when there is none."""
        list_path = Path(repo_root) / SYNC_LIST_NAME
        try:
            if list_path.is_symlink() or (list_path.exists() and not list_path.is_file()):
                raise SyncListError(f"{SYNC_LIST_NAME} must be a regular file")
            if not list_path.exists():
                return cls()
            if list_path.stat().st_size > MAX_SYNC_LIST_BYTES:
                raise SyncListError(f"{SYNC_LIST_NAME} is over {MAX_SYNC_LIST_BYTES} bytes")
            text = list_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise SyncListError(f"{SYNC_LIST_NAME} is not UTF-8 text") from exc
        except OSError as exc:
            raise SyncListError(f"{SYNC_LIST_NAME} could not be read") from exc
        return cls(patterns=parse_sync_list(text))


def parse_sync_list(text: str) -> tuple[str, ...]:
    """The patterns in a `.menhir-sync` body, in order, normalised to `/` separators."""
    patterns: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            raise SyncListError(
                f"{SYNC_LIST_NAME} only adds files; use .gitignore to leave one out"
            )
        pattern = line.replace("\\", "/").lstrip("/")
        if not pattern or pattern in {".", "./"} or ".." in pattern.split("/"):
            raise SyncListError(f"{SYNC_LIST_NAME} has a pattern outside the repository")
        patterns.append(pattern)
    if len(patterns) > MAX_SYNC_LIST_PATTERNS:
        raise SyncListError(f"{SYNC_LIST_NAME} has more than {MAX_SYNC_LIST_PATTERNS} patterns")
    return tuple(patterns)
