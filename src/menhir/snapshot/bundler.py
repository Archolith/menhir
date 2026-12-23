"""Client-side snapshot bundler: enumerate tracked files, plan a bundle, write a deterministic ZIP.

Plan: ``.agent/plans/menhir-mcp-snapshot-ingest-2026-09-16.md`` (P1 -- local bundler, inspect-only).

**Bytes come from the working tree; the file list comes from the index.** ``git ls-files`` says
which paths are tracked and what mode each carries, then every byte is read from disk as it is
right now. That is what makes dirty tracked work visible without ``git stash``, ``git add`` or any
other index mutation -- the P1 gate requires ``git status`` to be byte-identical before and after
a sync, so nothing here may write to the repository.

**This module shells out to git on purpose, which is the opposite of
:mod:`menhir.infrastructure.repo_topology`.** That module refuses to invoke git because it runs
server-side, where ``dubious ownership`` and missing worktree gitdirs made the subprocess fail on
directories it still had to classify. Here we are on the user's own machine, asking for tracked
paths and file modes -- facts that have no filesystem-only equivalent. The failure modes it warned
about are real, so every git failure surfaces as an actionable :class:`BundlerError` rather than a
traceback.

**Executable bits come from git, not from the filesystem.** ``os.access(X_OK)`` is meaningless on
Windows, so a bundle built there would flip every mode and change ``tree_digest`` for the same
content. Git's 100755/100644 is the same on every host.
"""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
import subprocess
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from menhir.snapshot.policy import (
    Decision,
    SelectionPolicy,
    secret_content_label,
    secret_risk_label,
)
from menhir.snapshot.sync_scope import SYNC_LIST_NAME, SyncListError, SyncScope, approvable
from menhir.snapshot.protocol import (
    CONTENT_PREFIX,
    MANIFEST_NAME,
    PROVENANCE_SELF_REPORTED,
    PROVISIONAL_LIMITS,
    FileRecord,
    GitProvenance,
    BundlePathError,
    Omission,
    OmissionReason,
    SnapshotLimits,
    SnapshotManifest,
    normalize_bundle_path,
    sha256_hex,
)

__all__ = [
    "ApprovalResult",
    "approve_secret_paths",
    "BundlePlan",
    "BundlerError",
    "Refusal",
    "build_plan",
    "estimate_archive_upper_bound",
    "resolve_repo_root",
    "write_bundle",
]

GitRunner = Callable[[Sequence[str]], bytes]

ERR_NOT_A_REPO = "snapshot.source.not_a_git_repository"
ERR_GIT_UNAVAILABLE = "snapshot.source.git_unavailable"
ERR_GIT_FAILED = "snapshot.source.git_failed"
ERR_UNMERGED = "snapshot.source.unmerged_paths"
ERR_CONTENT_CHANGED = "snapshot.bundle.content_changed_during_write"
ERR_SYNC_LIST = "snapshot.source.sync_list_invalid"
ERR_APPROVE_PATH = "snapshot.source.approve_path_invalid"
ERR_LIMIT_FILE_COUNT = "snapshot.limit.file_count"
ERR_LIMIT_TOTAL_BYTES = "snapshot.limit.total_bytes"

#: Fixed ZIP timestamp. The plan states that ZIP timestamps do not decide change detection, so
#: they are pinned: a bundle of identical content must be identical bytes, whenever it was built.
#: 1980-01-01 is the earliest the format can represent.
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)

#: Pinned so the archive is reproducible across zlib versions and Python releases.
_DEFLATE_LEVEL = 6

_GIT_TIMEOUT_S = 30.0


class BundlerError(RuntimeError):
    """A condition that stops a sync, with a stable code and an actionable message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Refusal:
    """A path whose upload is itself the harm. Blocks the sync until overridden."""

    path: str
    label: str


@dataclass(frozen=True)
class ApprovalResult:
    """One path given to :func:`approve_secret_paths`."""

    path: str
    #: The digest to approve, or None when no secret rule matches the file.
    sha256: str | None
    #: Whether the default or a `.menhir-sync` pattern selects the file. An approval does not.
    in_scope: bool


@dataclass(frozen=True)
class BundlePlan:
    """Everything decided before a byte is written."""

    root: Path
    manifest: SnapshotManifest
    refusals: tuple[Refusal, ...] = ()
    #: Tracked paths that no longer exist on disk. Not omissions: their absence IS the state the
    #: server should record, which is how a deletion reaches the graph at all.
    deleted: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return bool(self.refusals)


def _default_runner(repo_path: str) -> GitRunner:
    def run(args: Sequence[str]) -> bytes:
        try:
            completed = subprocess.run(
                ["git", "-C", repo_path, *args],
                capture_output=True,
                timeout=_GIT_TIMEOUT_S,
                check=True,
            )
        except FileNotFoundError as exc:
            raise BundlerError(
                ERR_GIT_UNAVAILABLE,
                "git was not found on PATH. `menhir sync` needs git to list tracked files.",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BundlerError(
                ERR_GIT_FAILED, f"git {args[0]} timed out after {_GIT_TIMEOUT_S:.0f}s."
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
            if "not a git repository" in detail.lower():
                raise BundlerError(
                    ERR_NOT_A_REPO,
                    "not a git repository. Snapshot sync covers git repositories in v1; "
                    "plain-directory support is a later phase.",
                ) from exc
            raise BundlerError(ERR_GIT_FAILED, f"git {args[0]} failed: {detail}") from exc
        return completed.stdout

    return run


def resolve_repo_root(path: str | os.PathLike[str], *, runner: GitRunner | None = None) -> Path:
    """Return the repository root containing *path*."""
    run = runner or _default_runner(str(path))
    out = os.fsdecode(run(["rev-parse", "--show-toplevel"])).strip()
    if not out:
        raise BundlerError(ERR_NOT_A_REPO, "git did not report a repository root.")
    return Path(out)


def _git_text(run: GitRunner, args: list[str]) -> str | None:
    """Run a git command for a provenance label. A missing answer is absent, never invented."""
    try:
        out = run(args).decode("utf-8", "replace").strip()
    except BundlerError:
        return None
    return out or None


def _collect_provenance(run: GitRunner) -> GitProvenance:
    """Describe the source checkout: base commit, its tree, branch label, and clean/dirty.

    Every field is a CLAIM about this machine -- see :class:`GitProvenance`. Each label call is
    individually optional, because a repository with no commits has no HEAD and a detached one has
    no branch, and neither is a reason to fail a sync.

    ``--untracked-files=no`` is the load-bearing flag in the dirty check: untracked files never
    enter the bundle, so they cannot make the bundled bytes differ from the base commit, and
    counting them would report almost every working repository as dirty for content it did not
    send. Staged-but-uncommitted changes DO count -- the bundler reads working-tree bytes, so they
    are in the snapshot.
    """
    base_commit = _git_text(run, ["rev-parse", "HEAD"])
    commit_tree = _git_text(run, ["rev-parse", "HEAD^{tree}"]) if base_commit else None
    branch = _git_text(run, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch == "HEAD":
        # Detached: `--abbrev-ref` echoes the literal, which is not a branch label.
        branch = None
    # Not optional: a failed or timed-out status must stop the sync rather than be stamped as a
    # clean tree, because `dirty=False` is a claim the server records.
    status = run(["status", "--porcelain", "--untracked-files=no"]).strip()
    return GitProvenance(
        base_commit=base_commit,
        commit_tree=commit_tree,
        branch=branch,
        dirty=bool(status),
        quality=PROVENANCE_SELF_REPORTED,
    )


@dataclass(frozen=True)
class _IndexEntry:
    mode: str
    path: str


def _displayable(path: str) -> str:
    """Make a path safe to put in the manifest even if it is not valid UTF-8.

    `git ls-files` output is decoded with ``surrogateescape``, so a filename in some other
    encoding survives as lone surrogates. Those cannot be re-encoded, and the manifest is
    serialized as UTF-8 -- so recording such a path verbatim turned one oddly-named file into a
    crash for the whole repository. Only omissions can reach this: a path that does not normalize
    is never bundled.
    """
    return path.encode("utf-8", "replace").decode("utf-8")


def _list_index(run: GitRunner, select: Sequence[str] = ()) -> list[_IndexEntry]:
    """Parse ``git ls-files -s -z --full-name``: ``<mode> <object> <stage>\\t<path>\\0``.

    ``--full-name`` makes every path relative to the repository root rather than to whatever
    directory git was invoked from. The caller binds the runner to the repository root anyway, so
    this is belt and braces -- but the failure it prevents is silent and expensive: paths relative
    to a subdirectory would be joined onto the root, every file would miss, and the snapshot would
    arrive looking like a repository whose entire contents had just been deleted.

    With *select* (``--exclude-from=`` and similar), only the tracked paths those patterns match are
    listed, which is how `.menhir-sync` is matched by git's own `.gitignore` rules.

    A non-zero stage means an unmerged path. Bundling one would upload a conflicted half-state and
    make the graph describe a tree that never existed, so it stops the sync.
    """
    raw = run(["ls-files", "-s", "-z", "--full-name", *(["-c", "-i", *select] if select else [])])
    entries: list[_IndexEntry] = []
    unmerged: list[str] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            meta, path_bytes = record.split(b"\t", 1)
            mode, _object_id, stage = meta.split(b" ")
        except ValueError as exc:
            raise BundlerError(
                ERR_GIT_FAILED, "could not parse `git ls-files -s -z` output."
            ) from exc
        path = path_bytes.decode("utf-8", "surrogateescape")
        if stage != b"0":
            unmerged.append(path)
            continue
        entries.append(_IndexEntry(mode=mode.decode("ascii"), path=path))
    if unmerged:
        raise BundlerError(
            ERR_UNMERGED,
            f"{len(unmerged)} path(s) have unresolved merge conflicts. "
            "Resolve them before syncing a snapshot.",
        )
    return entries


#: Windows reparse tags for a symlink and a junction. `stat` only defines them on Windows.
_REPARSE_TAG_SYMLINK = 0xA000000C
_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def _is_redirect(st: os.stat_result) -> bool:
    """True for a symlink or Windows junction (mount point), which stat() would silently follow."""
    if stat.S_ISLNK(st.st_mode):
        return True
    return getattr(st, "st_reparse_tag", 0) in (
        _REPARSE_TAG_SYMLINK,
        _REPARSE_TAG_MOUNT_POINT,
    )


def _within(root_resolved: Path, absolute: Path) -> bool:
    """Whether *absolute*, with every link and junction in its ancestry resolved, is under the root."""
    try:
        resolved = absolute.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return os.path.normcase(os.fspath(resolved)).startswith(
        os.path.normcase(os.fspath(root_resolved)).rstrip(os.sep) + os.sep
    )


def _read_contained(root_resolved: Path, absolute: Path) -> bytes:
    """Read a regular file that lies inside the repository, or raise OSError.

    The index says a tracked 100644 path is a regular file, but the working tree can hold a
    symlink or junction at that path (or in a parent directory) pointing anywhere. Following it
    would put a file from outside the repository into the bundle.
    """
    st = absolute.lstat()
    if _is_redirect(st) or not stat.S_ISREG(st.st_mode) or not _within(root_resolved, absolute):
        raise OSError(f"{absolute} is not a regular file inside the repository")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(absolute, flags)
    try:
        opened = os.fstat(fd)
        # The path may have been swapped after the checks above; only the checked file may be read.
        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(
            opened.st_mode
        ):
            raise OSError(f"{absolute} changed between the containment check and the read")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def _with_listed(scope: SyncScope, run: GitRunner) -> SyncScope:
    """*scope* with the tracked paths its patterns select, as git matches them."""
    if not scope.patterns or scope.listed:
        return scope
    # Through a file, not one `--exclude=` argument per pattern: a long list would pass the
    # 32,767-character Windows command-line limit. mkstemp creates the file exclusively in the
    # system temp directory, outside the repository.
    fd, list_path = tempfile.mkstemp(prefix="menhir-sync-", suffix=".patterns")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(f"{pattern}\n" for pattern in scope.patterns))
        entries = _list_index(run, [f"--exclude-from={list_path}"])
    finally:
        with contextlib.suppress(OSError):
            os.unlink(list_path)
    return scope.with_listed(frozenset(entry.path for entry in entries))


def _approval_targets(
    paths: Sequence[str | os.PathLike[str]], base: Path, runner: GitRunner | None
) -> list[tuple[str | os.PathLike[str], Path]]:
    """Each path as an absolute location: from *base*, else from *base*'s repository root."""
    base_root: list[Path | None] = []

    def candidate_for(raw: str | os.PathLike[str]) -> Path:
        if os.path.isabs(raw) or os.path.lexists(base / raw):
            return base / raw
        if not base_root:
            try:
                base_root.append(resolve_repo_root(base, runner=runner))
            except BundlerError:
                base_root.append(None)
        root = base_root[0]
        return (root if root is not None else base) / raw

    # Resolve each parent only, so a symlinked file is refused by the read, not followed.
    return [
        (raw, Path(os.path.realpath(candidate.parent)) / candidate.name)
        for raw in paths
        for candidate in [candidate_for(raw)]
    ]


@dataclass(frozen=True)
class _ApprovalContext:
    root_resolved: Path
    scope: SyncScope
    policy: SelectionPolicy
    #: Tracked path -> index entry, and case-folded path -> tracked spellings.
    tracked: dict[str, _IndexEntry]
    folded: dict[str, list[str]]


def _tracked_spelling(raw: str | os.PathLike[str], path: str, ctx: _ApprovalContext) -> str:
    """Git's own spelling of *path*, so an approval typed in other case still applies."""
    if path in ctx.tracked:
        return path
    spellings = ctx.folded.get(path.casefold(), [])
    if len(spellings) == 1:
        return spellings[0]
    raise BundlerError(
        ERR_APPROVE_PATH,
        f"{os.fspath(raw)} is not tracked by git, so a sync never sends it; nothing approved.",
    )


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _approval_for(
    raw: str | os.PathLike[str], absolute: Path, ctx: _ApprovalContext
) -> ApprovalResult:
    try:
        typed = normalize_bundle_path(absolute.relative_to(ctx.root_resolved).as_posix())
        size = absolute.lstat().st_size
    except (ValueError, OSError) as exc:
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} is not a regular file inside the repository; nothing approved.",
        ) from exc
    path = _tracked_spelling(raw, typed, ctx)
    if path != typed and not _same_file(absolute, ctx.root_resolved / path):
        # On a case-sensitive filesystem `Foo.pem` and `foo.pem` are two files; only the
        # tracked one may be hashed under the tracked name.
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} is not tracked by git, so a sync never sends it; nothing approved.",
        )
    if size > ctx.policy.max_file_bytes:
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} is over the {ctx.policy.max_file_bytes}-byte per-file limit, so it "
            "is never sent and needs no approval; nothing approved.",
        )
    verdict = ctx.policy.classify(path, size)
    if ctx.tracked[path].mode in {"120000", "160000"} or verdict.decision is Decision.OMIT:
        reason = verdict.explanation or "it is a symlink or a submodule."
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} is never sent: {reason} Nothing approved.",
        )
    try:
        data = _read_contained(ctx.root_resolved, absolute)
    except OSError as exc:
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} is not a regular file inside the repository; nothing approved.",
        ) from exc
    matched = secret_risk_label(path) or secret_content_label(data)
    if matched and not approvable(path):
        raise BundlerError(
            ERR_APPROVE_PATH,
            f"{os.fspath(raw)} has a name an approval line cannot hold (leading or trailing "
            "spaces, or other whitespace); send it with --allow-path instead. Nothing approved.",
        )
    return ApprovalResult(
        path=path,
        sha256=sha256_hex(data) if matched else None,
        in_scope=ctx.scope.includes(path),
    )


def approve_secret_paths(
    paths: Sequence[str | os.PathLike[str]],
    *,
    cwd: str | os.PathLike[str] | None = None,
    runner: GitRunner | None = None,
    max_file_bytes: int = PROVISIONAL_LIMITS.max_file_bytes,
) -> list[ApprovalResult]:
    """The `.menhir-sync` approval for each file a secret rule matches, for its current bytes.

    Reads only: the caller shows the lines for the user to add and commit. Menhir never edits
    `.menhir-sync`, so a repository cannot steer a write through it (round 9).

    *paths* are relative to *cwd* (default: the current directory), or failing that to the
    repository root, so the path a refusal printed works from anywhere in the repository. They must
    be files git tracks that a sync would otherwise send (under the per-file limit, outside the
    directories the scanner skips), in one repository, the one holding the first of them. An
    approval is recorded in git's spelling of the path, whatever case was typed. A file no secret rule matches needs no approval and gets none (``sha256`` is None).
    """
    base = Path(os.path.abspath(cwd if cwd is not None else os.getcwd()))
    targets = _approval_targets(paths, base, runner)
    if not targets:
        return []
    first_dir = targets[0][1].parent
    if not first_dir.is_dir():
        raise BundlerError(ERR_APPROVE_PATH, f"{os.fspath(targets[0][0])} is not in a directory.")
    repo_root = resolve_repo_root(first_dir, runner=runner)
    try:
        scope = SyncScope.load(repo_root)
    except SyncListError as exc:
        raise BundlerError(ERR_SYNC_LIST, str(exc)) from exc
    run = runner or _default_runner(str(repo_root))
    scope = _with_listed(scope, run)
    tracked = {entry.path: entry for entry in _list_index(run)}
    folded: dict[str, list[str]] = {}
    for tracked_path in tracked:
        folded.setdefault(tracked_path.casefold(), []).append(tracked_path)
    ctx = _ApprovalContext(
        root_resolved=repo_root.resolve(),
        scope=scope,
        policy=SelectionPolicy(max_file_bytes=max_file_bytes),
        tracked=tracked,
        folded=folded,
    )
    results: dict[str, ApprovalResult] = {}
    for raw, absolute in targets:
        result = _approval_for(raw, absolute, ctx)
        results.setdefault(result.path, result)
    return list(results.values())


def build_plan(
    root: str | os.PathLike[str],
    *,
    display_name: str | None = None,
    policy: SelectionPolicy | None = None,
    limits: SnapshotLimits = PROVISIONAL_LIMITS,
    project_id: str | None = None,
    source_id: str | None = None,
    runner: GitRunner | None = None,
    scope: SyncScope | None = None,
) -> BundlePlan:
    """Enumerate, classify, hash, and produce the manifest. Reads the repository; never writes it.

    *root* may be any directory inside the repository; the snapshot always covers the whole
    repository. Enumerating only the subtree the command was run from would produce a bundle that
    looks like a complete snapshot of the project and is missing most of it -- and the server
    prunes what a complete snapshot does not contain.
    """
    run = runner or _default_runner(str(root))
    repo_root = resolve_repo_root(root, runner=run)
    if runner is None:
        # Re-bind to the repository root so `menhir sync src/` still enumerates the whole project.
        run = _default_runner(str(repo_root))
    root_resolved = repo_root.resolve()
    active_policy = policy or SelectionPolicy(max_file_bytes=limits.max_file_bytes)
    if scope is None:
        # What the scanner reads plus `.menhir-sync` (#814). Naming a path with `--allow-path`
        # is asking to send it, so it is in scope too.
        try:
            scope = SyncScope.load(repo_root)
        except SyncListError as exc:
            raise BundlerError(ERR_SYNC_LIST, str(exc)) from exc
    scope = _with_listed(scope, run)
    overridden: list[str] = []

    records: list[FileRecord] = []
    omissions: list[Omission] = []
    refusals: list[Refusal] = []
    deleted: list[str] = []
    total_bytes = 0
    over_file_count = False

    for entry in _list_index(run):
        # Normalize first: a path git reports that this contract cannot represent is an omission,
        # not a crash, so one pathological filename cannot make a repository unsyncable.
        try:
            path = normalize_bundle_path(entry.path, limits)
        except ValueError:
            omissions.append(
                Omission(path=_displayable(entry.path), reason=OmissionReason.UNREADABLE)
            )
            continue

        if entry.mode == "160000":
            omissions.append(Omission(path=path, reason=OmissionReason.SUBMODULE))
            continue
        if entry.mode == "120000":
            omissions.append(Omission(path=path, reason=OmissionReason.SYMLINK))
            continue

        absolute = repo_root / path
        try:
            stat_result = absolute.lstat()
        except OSError:
            # Tracked but absent: an upstream deletion, which the snapshot must express -- unless
            # a sync would never have sent it, in which case it is no deletion of anything sent.
            if scope.includes(path) or path in active_policy.allowed_secret_paths:
                deleted.append(path)
            continue
        if _is_redirect(stat_result):
            omissions.append(Omission(path=path, reason=OmissionReason.SYMLINK))
            continue
        if not stat.S_ISREG(stat_result.st_mode) or not _within(root_resolved, absolute):
            omissions.append(Omission(path=path, reason=OmissionReason.UNREADABLE))
            continue

        # Classify on the stat size, BEFORE reading: invariant 6 wants the limit enforced ahead of
        # allocation, not after a 900 MB read has already happened.
        verdict = active_policy.classify(path, stat_result.st_size)
        if verdict.decision is Decision.OMIT:
            omissions.append(Omission(path=path, reason=verdict.reason))
            continue
        if not (scope.includes(path) or path in active_policy.allowed_secret_paths):
            # Outside the sync scope, so it stays on this machine whatever it holds -- a real
            # `.env` included -- and is declared so the server does not read it as deleted.
            omissions.append(Omission(path=path, reason=OmissionReason.NOT_SELECTED))
            continue
        # A `.menhir-sync` approval binds a secret match to exact bytes, so a name match it
        # covers is read and hashed before it is decided (#814, owner decision Dec 23, 2026).
        approved_digest = scope.approvals.get(path)
        if verdict.decision is Decision.REFUSE:
            if stat_result.st_size > active_policy.max_file_bytes:
                # Never sent whatever it holds, so it is an omission, not a refusal nobody could
                # clear: `--approve` rightly refuses a file a sync never sends (round 8). Checked
                # from the stat size, before any read (invariant 6).
                omissions.append(Omission(path=path, reason=OmissionReason.OVERSIZE))
                continue
            if approved_digest is None:
                refusals.append(Refusal(path=path, label=verdict.explanation))
                continue

        # Counted only for files that would be bundled, so excluded, oversized and name-refused
        # paths past the limit neither trip it nor hide a later secret-name refusal. Files past
        # the limit are not read, so their CONTENTS are not checked; the error below says so.
        if len(records) >= limits.max_file_count:
            over_file_count = True
            continue

        try:
            data = _read_contained(root_resolved, absolute)
        except OSError:
            omissions.append(Omission(path=path, reason=OmissionReason.UNREADABLE))
            continue
        if len(data) > limits.max_file_bytes:
            # The file grew between stat and read. Re-checking after decode is the same rule
            # invariant 6 applies server-side, for the same reason.
            omissions.append(Omission(path=path, reason=OmissionReason.OVERSIZE))
            continue
        digest = sha256_hex(data)
        content_verdict = active_policy.classify_content(path, data)
        secret_label = (
            verdict.explanation
            if verdict.decision is Decision.REFUSE
            else content_verdict.explanation
            if content_verdict.decision is Decision.REFUSE
            else None
        )
        if secret_label is not None:
            if approved_digest != digest:
                refusals.append(
                    Refusal(
                        path=path,
                        label=secret_label
                        if approved_digest is None
                        else f"{secret_label}; changed since it was approved in "
                        f"{SYNC_LIST_NAME}, so check it and approve it again",
                    )
                )
                continue
            # Approved for exactly these bytes.
            overridden.append(path)
        elif path in active_policy.allowed_secret_paths and (
            secret_risk_label(path) or secret_content_label(data)
        ):
            # Sent on the user's one-run override. The manifest says so, so the server's own
            # check can tell an approved match from one that slipped past this client.
            overridden.append(path)

        total_bytes += len(data)
        if total_bytes > limits.max_total_bytes:
            raise BundlerError(
                ERR_LIMIT_TOTAL_BYTES,
                f"snapshot exceeds the {limits.max_total_bytes}-byte total limit.",
            )
        records.append(
            FileRecord(
                path=path,
                size=len(data),
                sha256=digest,
                executable=entry.mode == "100755",
            )
        )

    if over_file_count:
        extra = (
            f" {len(refusals)} path(s) are also refused by the secret-risk policy."
            if refusals
            else ""
        )
        extra += (
            " Files past the limit were not read, so their contents were not checked for secrets."
        )
        raise BundlerError(
            ERR_LIMIT_FILE_COUNT,
            f"snapshot exceeds the {limits.max_file_count}-file limit.{extra}",
        )

    try:
        manifest = SnapshotManifest.build(
            display_name=display_name or repo_root.name,
            files=records,
            omissions=omissions,
            project_id=project_id,
            source_id=source_id,
            provenance=_collect_provenance(run),
            deleted_count=len(deleted),
            allowed_secret_paths=overridden,
        )
    except BundlePathError as exc:
        # Two tracked paths that collide on a case-insensitive or NFD filesystem.
        raise BundlerError(exc.code, f"{exc.code}: {exc.path}") from exc
    return BundlePlan(
        root=repo_root,
        manifest=manifest,
        refusals=tuple(refusals),
        deleted=tuple(deleted),
    )


#: ZIP per-entry fixed cost: 30-byte local header + 46-byte central directory record, plus the
#: filename stored twice. The end-of-central-directory record adds 22 bytes once.
_ZIP_ENTRY_FIXED = 76
_ZIP_EOCD = 22


def _deflate_worst_case(size: int) -> int:
    """Deflate's guaranteed ceiling: incompressible input grows by ~5 bytes per 16 KiB block."""
    return size + (size // 1000) + 16


def estimate_archive_upper_bound(manifest: SnapshotManifest) -> int:
    """Upper bound on the archive size, assuming every byte is incompressible.

    Deliberately a bound rather than a prediction. A real figure means compressing the whole
    repository, which is the work ``--check`` exists to avoid, and a guessed compression ratio
    would be a number the user could not act on. Real archives come in well under this.
    """
    total = _ZIP_EOCD
    total += _ZIP_ENTRY_FIXED + 2 * len(MANIFEST_NAME) + _deflate_worst_case(
        len(manifest.to_canonical_bytes())
    )
    for record in manifest.files:
        name_len = len((CONTENT_PREFIX + record.path).encode("utf-8"))
        total += _ZIP_ENTRY_FIXED + 2 * name_len + _deflate_worst_case(record.size)
    return total


def write_bundle(plan: BundlePlan, target: BinaryIO) -> None:
    """Write the deterministic ZIP for *plan* into *target*.

    Determinism is not incidental: the server verifies a digest over these bytes, and a resumed
    upload re-sends chunks of an archive the client must be able to rebuild identically. Fixed
    entry order, a pinned timestamp, a fixed compression level, and modes taken from the manifest
    are what buy that.

    Each file is re-hashed as it is written. A mismatch means the working tree changed between
    planning and writing -- the snapshot would then disagree with its own manifest, so it stops
    rather than shipping a bundle whose digest the server will reject after the whole upload.
    """
    if plan.blocked:
        raise BundlerError(
            "snapshot.bundle.refused",
            f"{len(plan.refusals)} path(s) are refused by the secret-risk policy.",
        )
    manifest_bytes = plan.manifest.to_canonical_bytes()
    root_resolved = plan.root.resolve()
    with zipfile.ZipFile(target, "w") as archive:
        info = zipfile.ZipInfo(MANIFEST_NAME, date_time=_ZIP_EPOCH)
        info.external_attr = 0o644 << 16
        info.create_system = 3
        _write_entry(archive, info, manifest_bytes)

        for record in plan.manifest.files:
            try:
                data = _read_contained(root_resolved, plan.root / record.path)
            except OSError as exc:
                raise BundlerError(
                    ERR_CONTENT_CHANGED,
                    "a file changed or became unreadable while the bundle was being written; "
                    "re-run the sync.",
                ) from exc
            if sha256_hex(data) != record.sha256:
                raise BundlerError(
                    ERR_CONTENT_CHANGED,
                    "a file changed while the bundle was being written; re-run the sync.",
                )
            entry = zipfile.ZipInfo(CONTENT_PREFIX + record.path, date_time=_ZIP_EPOCH)
            entry.external_attr = (0o755 if record.executable else 0o644) << 16
            entry.create_system = 3
            _write_entry(archive, entry, data)


def _write_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo, data: bytes) -> None:
    """Write one entry with compression and level stated per entry.

    Both arguments are passed here rather than to the ``ZipFile`` constructor because a manually
    built ``ZipInfo`` carries its own ``compress_type``, which defaults to ``ZIP_STORED`` and wins
    over the archive-level setting. Menhir's own tree went out 4x larger than it needed to be
    before this was measured, and nothing failed: stored entries are perfectly deterministic, so
    the determinism tests stayed green while every upload carried uncompressed bytes. Pinning the
    level explicitly also keeps the archive reproducible if zlib's default ever changes.
    """
    archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=_DEFLATE_LEVEL)
