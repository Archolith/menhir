"""Which tracked files `menhir sync` may send: what the scanner reads, plus what the project lists.

Issue #814. The archive used to carry every tracked file a name rule did not refuse, so a sync
was only as safe as the list of secret names was complete, and every review of that list found
another way a credential is stored. The default is now an allowlist instead.

**The default is what the structure scanner reads, plus code.** The server builds the structure
graph from source files, dependency and build manifests and README-style descriptions, and checks
whether a few build files exist (`gradlew`). Code in a language the scanner does not parse
(`.rb`, `.php`, `.sql`) is sent too, because it becomes a file row and can carry a test runner.
Other files -- config, data, other docs -- appear in that graph as file rows only, and they are
where most credentials live. So by default they stay on the machine and are declared in the
manifest as ``not_selected``, which a snapshot treats as an omission, never as a deletion. A
snapshot's graph therefore lists fewer file rows than a local scan of the same checkout; its
symbols, imports, stack and test runners are the same.

**The project adds to it with `.menhir-sync`.** One pattern per line at the repository root, in
`.gitignore` syntax, and matched by git itself (`git ls-files --cached --ignored --exclude=...`),
so the semantics are git's own rather than a reimplementation: ``*.yaml`` at any depth,
``deploy/*.json`` from the root, ``deploy/**``, ``docs/`` for a directory, ``/docs`` anchored. Four
review rounds each found a bug in the hand-written matcher this replaced, which is why it is
gone (#814 round 8). A leading ``./`` is read as the anchoring ``/`` it means.

Blank lines and lines starting with ``#`` are ignored. A listed file is still checked for secret
names and contents and refused like any other; listing it widens what may be sent, never what may
be sent unchecked. There is no way to remove a default file here: `.gitignore` already does that.

**Approvals are tied to content.** A line ``approve sha256:<hex> <path>`` (written by
`menhir sync --approve <path>`) sends that file although a secret rule matches it, as long as its
bytes still hash to that digest. Any edit voids the approval and the file is refused again, so an
approval says "these bytes are a known fixture", never "this path may hold anything" (owner
decisions of September 16 and December 23, 2026). An approved path is in scope. Approvals live in
the committed file, so a reviewer sees each one.

`--allow-path` also puts its path in scope, because naming a path is asking to send it.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from menhir.infrastructure.polyglot_treesitter_core import EXT_TO_LANG
from menhir.infrastructure.project_scanner_core import _MANIFEST_PATTERN, _STACK_SIGNALS
from menhir.infrastructure.project_scanner_dependencies import _EXTENSION_FAMILY

__all__ = [
    "SYNC_LIST_NAME",
    "SyncListError",
    "SyncScope",
    "approval_line",
    "parse_sync_list",
    "scanner_reads",
    "write_approvals",
]

#: The project's own list, at the repository root.
SYNC_LIST_NAME = ".menhir-sync"
#: Bounds on the list, so a hostile or generated file cannot make every path check expensive.
MAX_SYNC_LIST_BYTES = 64 * 1024
MAX_SYNC_LIST_PATTERNS = 1000
MAX_DOUBLE_STARS = 8

#: Files the scanner parses for symbols, imports and routes, the extensions it maps to a test-runner
#: family, and other code it keeps as file rows. Config, data and shell scripts (deploy scripts
#: often export credentials) are deliberately absent; `.menhir-sync` can add them.
_SOURCE_SUFFIXES = frozenset(
    {".py", *EXT_TO_LANG, *_EXTENSION_FAMILY}
    | {
        ".c", ".cc", ".cjs", ".clj", ".cpp", ".cs", ".cts", ".cxx", ".dart", ".ex", ".exs",
        ".fs", ".go", ".groovy", ".h", ".hh", ".hpp", ".hs", ".java", ".jl", ".js", ".jsx",
        ".kt", ".kts", ".lua", ".m", ".mjs", ".ml", ".mts", ".php", ".pl", ".r", ".rb",
        ".rs", ".scala", ".sql", ".svelte", ".swift", ".ts", ".tsx", ".vue", ".zig",
    }
)
#: Build and dependency manifests: read for dependencies and test runners, or their presence
#: decides the stack, so leaving one out would change the graph.
_MANIFEST_NAMES = frozenset(
    {name for name, _stack in _STACK_SIGNALS} | {"package.json", "pyproject.toml", "setup.cfg"}
)
#: Where the scanner reads a project's description, and the ignore files its walk mode reads.
_DESCRIPTION_NAMES = frozenset({"claude.md", "agents.md"})
#: README with a documentation extension, or none. `readme_secrets.json` is data, not a README.
_README_SUFFIXES = frozenset({"", ".md", ".rst", ".txt", ".adoc"})
#: `gradlew`'s presence picks `./gradlew test` over `gradle test`.
_ALWAYS_NAMES = frozenset({".gitignore", "gradlew", SYNC_LIST_NAME})


_APPROVAL = re.compile(r"^approve\s+sha256:([0-9a-f]{64})\s+(\S(?:.*\S)?)$")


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
    stem, suffix = posixpath.splitext(lowered)
    if (stem == "readme" and suffix in _README_SUFFIXES) or lowered in _DESCRIPTION_NAMES:
        return True
    return suffix in _SOURCE_SUFFIXES


@dataclass(frozen=True)
class SyncScope:
    """The default set plus the project's listed patterns and approvals."""

    patterns: tuple[str, ...] = ()
    #: Path -> the sha256 its bytes must have for a secret match to be sent anyway.
    approvals: Mapping[str, str] = field(default_factory=dict)
    #: The tracked paths git says *patterns* select. The bundler fills it (``with_listed``) by
    #: asking git, so a scope with patterns and no answer yet selects nothing extra.
    listed: frozenset[str] = frozenset()

    def includes(self, path: str) -> bool:
        return scanner_reads(path) or path in self.approvals or path in self.listed

    def with_listed(self, listed: frozenset[str]) -> SyncScope:
        return replace(self, listed=listed)

    def git_exclude_args(self) -> list[str]:
        """``--exclude=`` arguments that make ``git ls-files -c -i`` list what *patterns* select."""
        return [f"--exclude={pattern}" for pattern in self.patterns]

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
        patterns, approvals = parse_sync_list(text)
        return cls(patterns=patterns, approvals=approvals)


def _check_path(path: str) -> str:
    segments = path.split("/")
    if path.startswith("/") or "" in segments or "." in segments or ".." in segments:
        raise SyncListError(f"{SYNC_LIST_NAME} approves a path outside the repository")
    return path


def approval_line(path: str, sha256: str) -> str:
    return f"approve sha256:{sha256} {path}"


def parse_sync_list(text: str) -> tuple[tuple[str, ...], dict[str, str]]:
    """The patterns (in order, `/`-separated) and approvals in a `.menhir-sync` body."""
    patterns: list[str] = []
    approvals: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.split(None, 1)[0] == "approve":
            match = _APPROVAL.match(line)
            if match is None:
                raise SyncListError(
                    f"{SYNC_LIST_NAME} has an approval that is not `approve sha256:<hex> <path>`"
                )
            approvals[_check_path(match.group(2))] = match.group(1)
            continue
        if line.startswith("!"):
            raise SyncListError(
                f"{SYNC_LIST_NAME} only adds files; use .gitignore to leave one out"
            )
        # `./config.yaml` means the root file; in `.gitignore` syntax that is `/config.yaml`.
        pattern = "/" + line[2:] if line.startswith("./") else line
        segments = [segment for segment in pattern.split("/") if segment]
        if not segments or ".." in segments or "." in segments:
            raise SyncListError(f"{SYNC_LIST_NAME} has a pattern outside the repository")
        # git's matcher is exponential in consecutive `**` segments, which mean the same as one,
        # so they are collapsed; a cap on the rest keeps a hostile list from stalling a sync.
        while "/**/**" in pattern or pattern.startswith("**/**"):
            pattern = pattern.replace("/**/**", "/**").replace("**/**", "**", 1)
        if pattern.split("/").count("**") > MAX_DOUBLE_STARS:
            raise SyncListError(
                f"{SYNC_LIST_NAME} has a pattern with more than {MAX_DOUBLE_STARS} `**` segments"
            )
        patterns.append(pattern)
    if len(patterns) + len(approvals) > MAX_SYNC_LIST_PATTERNS:
        raise SyncListError(f"{SYNC_LIST_NAME} has more than {MAX_SYNC_LIST_PATTERNS} lines")
    return tuple(patterns), approvals


def write_approvals(repo_root: Path, approved: Mapping[str, str]) -> Path:
    """Add or replace the approval lines for *approved* in `.menhir-sync`, keeping the rest.

    Each path's old approval is dropped, so approving a changed file replaces its digest rather than
    leaving the stale one beside it. The result is parsed again before it is written.
    """
    list_path = Path(repo_root) / SYNC_LIST_NAME
    if list_path.is_symlink():
        raise SyncListError(f"{SYNC_LIST_NAME} must be a regular file")
    try:
        existing = list_path.read_text(encoding="utf-8") if list_path.exists() else ""
    except UnicodeDecodeError as exc:
        raise SyncListError(f"{SYNC_LIST_NAME} is not UTF-8 text") from exc
    kept: list[str] = []
    for raw in existing.splitlines():
        match = _APPROVAL.match(raw.strip())
        if match and match.group(2) in approved:
            continue
        kept.append(raw)
    for path in sorted(approved):
        kept.append(approval_line(_check_path(path), approved[path]))
    body = "\n".join(kept).strip("\n") + "\n"
    parse_sync_list(body)
    if len(body.encode("utf-8")) > MAX_SYNC_LIST_BYTES:
        raise SyncListError(f"{SYNC_LIST_NAME} would be over {MAX_SYNC_LIST_BYTES} bytes")
    # Written beside the list and renamed over it, so an interrupted write cannot leave a
    # half-written list that stops every later sync.
    staged = list_path.with_name(f"{SYNC_LIST_NAME}.tmp")
    staged.write_text(body, encoding="utf-8")
    os.replace(staged, list_path)
    return list_path
