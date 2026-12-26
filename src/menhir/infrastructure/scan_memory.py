"""What earlier scans learned from each file, kept on the machine that scans.

A scan reads every file, and most of them have not changed since the last one. ``ScanMemory`` keeps the
result of reading a file under the hash of its content, one SQLite file per project in the state
directory. It is a cache: a scan gives the same result without it, only later.

What makes a remembered result safe to use:

* **Same content.** Size and times tell quickly that a file is unchanged. When they differ, the hash
  decides, so a branch switch and back costs a hash and no parsing.
* **Same rules.** The file is emptied when the scanner's own source, a grammar or Python changed.
* **One scan at a time.** A scan holds the write lock from start to end and commits only when it is
  whole. A second scan of the same project runs without memory.

A result that also rests on other files is checked by whoever remembers it (``scan_memory_links`` and
``scan_memory_python``).
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import io
import logging
import os
import pickle
import re
import sqlite3
import sys
import time
import zlib
from collections.abc import Callable, Iterable, Iterator
from functools import cache
from importlib.metadata import distributions
from pathlib import Path
from types import TracebackType
from typing import TypeVar

from menhir.infrastructure.path_containment import is_contained_regular_file
from menhir.infrastructure.paths import state_dir

logger = logging.getLogger(__name__)

_Value = TypeVar("_Value")

#: Raise when the tables or the way values are stored change.
_FORMAT = 1
#: A file written this shortly before the scan can change again without its time moving.
_SETTLED_SECONDS = 2.0
_COMPRESS_BYTES = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_memory_about (name TEXT PRIMARY KEY, value BLOB) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS scan_memory_files (path TEXT PRIMARY KEY, stamp TEXT, content BLOB) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS scan_memory_parts (
    part TEXT, path TEXT, content BLOB, value BLOB, PRIMARY KEY (part, path)
) WITHOUT ROWID;
"""


class _Loader(pickle.Unpickler):
    """Loads only what this package stores: plain values, its own records and syntax nodes."""

    _BUILTINS = frozenset({"set", "frozenset", "complex", "Ellipsis"})
    _OWN = re.compile(r"menhir\.infrastructure\.(?:project_scanner|polyglot_treesitter|scan_memory)\w*")

    def find_class(self, module: str, name: str) -> object:
        if (
            self._OWN.fullmatch(module) or module in ("ast", "_ast")
            or (module == "builtins" and name in self._BUILTINS)
            or (module, name) == ("collections", "Counter")
        ):
            return super().find_class(module, name)
        raise pickle.UnpicklingError(f"unexpected {module}.{name} in a scan memory")


def _pack(value: object) -> bytes:
    data = pickle.dumps(value, protocol=5)
    return b"z" + zlib.compress(data, 1) if len(data) > _COMPRESS_BYTES else b"p" + data


def _unpack(stored: bytes) -> object:
    data = zlib.decompress(stored[1:]) if stored[:1] == b"z" else stored[1:]
    return _Loader(io.BytesIO(data)).load()


def digest(value: object) -> str:
    """A hash that is equal for equal values in any process, whatever order a set or dict has."""
    return hashlib.blake2b(_canonical(value).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


def _canonical(value: object) -> str:
    if isinstance(value, ast.AST):
        return ast.dump(value)  # without line numbers
    if isinstance(value, dict):
        return "{" + ",".join(sorted(f"{_canonical(k)}:{_canonical(v)}" for k, v in value.items())) + "}"
    if isinstance(value, (set, frozenset)):
        return "<" + ",".join(sorted(map(_canonical, value))) + ">"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(_canonical, value)) + "]"
    if dataclasses.is_dataclass(value):
        parts = (
            f"{f.name}={_canonical(getattr(value, f.name))}"
            for f in dataclasses.fields(value) if not f.metadata.get("only_own_file")
        )
        return f"{type(value).__name__}({','.join(parts)})"
    return repr(value)


@cache
def _scanner_rules() -> str:
    """Names the rules a stored result was made with: the scanner's source, its grammars and Python."""
    here = Path(__file__).parent
    found = hashlib.blake2b(f"{_FORMAT}:{sys.version}".encode(), digest_size=16)
    names = {p for pattern in ("project_scanner*.py", "polyglot_*.py", "scan_memory*.py") for p in here.glob(pattern)}
    names |= {here / "text_io.py", here.parent / "domain" / "utils.py"}
    for source in sorted(names):
        found.update(source.name.encode())
        found.update(source.read_bytes())
    for name, version in sorted(
        (str(d.metadata["Name"]), d.version) for d in distributions() if "tree" in str(d.metadata["Name"]).lower()
    ):
        found.update(f"{name}={version}".encode())
    return found.hexdigest()


class ScanStopped(Exception):
    """A background scan ended early. The text says why."""


class ScanMemory:
    """The memory of one project for one scan. Without a *path* it remembers nothing.

    Use it as a context manager. What the scan stores is kept only when the block ends without an error.
    A *fresh* one forgets the scans before this one. While another scan of the project uses the memory, it
    waits up to *wait_s* seconds and then goes without. *stop* is called before each read; it raises
    `ScanStopped` to end the scan.
    """

    def __init__(
        self, path: Path | None = None, *, fresh: bool = False, wait_s: float = 0,
        stop: Callable[[], None] | None = None,
    ) -> None:
        self._path = path
        self._fresh = fresh
        self._wait_s = wait_s
        self._stop = stop
        self._db: sqlite3.Connection | None = None
        self._content: dict[str, bytes] = {}  # path -> hash of what the file holds now
        self._gone: list[str] = []

    @property
    def active(self) -> bool:
        return self._db is not None

    def __enter__(self) -> ScanMemory:
        if self._path is None or self._db is not None:
            return self
        try:
            self._db = self._open(self._path, self._fresh, self._wait_s)
        except (sqlite3.Error, OSError) as error:
            logger.info("Scan runs without memory: %s", error)
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        db, self._db = self._db, None
        if db is None:
            return
        try:
            db.execute("ROLLBACK" if kind else "COMMIT")
        except sqlite3.Error as failed:
            logger.warning("Scan memory was not kept: %s", failed)
        finally:
            db.close()

    @staticmethod
    def _open(path: Path, fresh: bool, wait_s: float) -> sqlite3.Connection:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))  # private from the start, its journal too
        db = sqlite3.connect(path, timeout=wait_s, isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA synchronous = OFF")  # a cache: losing it costs one full scan
            db.execute("PRAGMA secure_delete = ON")  # what a file no longer says is not left behind
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA.split(";"):
                db.execute(statement)
            row = db.execute("SELECT value FROM scan_memory_about WHERE name = 'rules'").fetchone()
            if fresh or row is None or row[0] != _scanner_rules():
                for table in ("scan_memory_about", "scan_memory_files", "scan_memory_parts"):
                    db.execute(f"DELETE FROM {table}")  # noqa: S608 - three fixed names
                db.execute("INSERT INTO scan_memory_about VALUES ('rules', ?)", (_scanner_rules(),))
        except sqlite3.OperationalError:  # another scan holds the lock
            db.close()
            raise
        except sqlite3.DatabaseError:  # not a database, or a broken one
            db.close()
            path.unlink(missing_ok=True)
            raise
        return db

    def _failed(self, error: Exception) -> None:
        """Go on without memory: nothing of this scan is kept, and nothing more is read."""
        logger.warning("Scan memory stopped working, reading every file instead: %s", error)
        db, self._db = self._db, None
        if db is not None:
            db.close()

    # -- which files are the same ------------------------------------------------------------

    def begin(self, root: Path, paths: Iterable[str]) -> None:
        """Find out which of *paths* hold what they held at the last scan. Call before reading any."""
        if self._db is None:
            return
        now = time.time()
        try:
            stored = {path: (stamp, content) for path, stamp, content in self._db.execute("SELECT * FROM scan_memory_files")}
            rows = []
            for path in paths:
                stamp, content = self._look(root, path, now, *stored.pop(path, ("", b"")))
                self._content[path] = content
                rows.append((path, stamp, content))
            self._gone = sorted(stored)
            self._db.execute("DELETE FROM scan_memory_files")
            self._db.executemany("INSERT INTO scan_memory_files VALUES (?, ?, ?)", rows)
        except sqlite3.Error as error:
            self._failed(error)

    @staticmethod
    def _look(root: Path, path: str, now: float, old_stamp: str, old_content: bytes) -> tuple[str, bytes]:
        """The stamp and content hash of one file; an empty hash never matches.

        The stamp is taken before the hash and the hash before the scan reads the file. So a file that
        changes in between shows another stamp and another hash next time.
        """
        full = root / path
        try:
            info = full.stat()
            stamp = f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
            if stamp == old_stamp and old_content:
                return stamp, old_content
            if not is_contained_regular_file(full, root):
                return "", b""
            content = hashlib.blake2b(full.read_bytes(), digest_size=16).digest()
        except OSError:
            return "", b""
        settled = now - max(info.st_mtime, info.st_ctime) > _SETTLED_SECONDS
        return stamp if settled else "", content

    def finish(self) -> None:
        """Drop what is remembered of files the scan no longer has."""
        if self._db is None:
            return
        try:
            if self._gone:
                self._db.execute("DELETE FROM scan_memory_parts WHERE path NOT IN (SELECT path FROM scan_memory_files)")
        except sqlite3.Error as error:
            self._failed(error)

    @property
    def gone(self) -> list[str]:
        """Files of the last scan that this one does not have."""
        return self._gone

    # -- what was learned --------------------------------------------------------------------

    def recall(
        self, part: str, path: str, make: Callable[[], _Value], valid: Callable[[_Value], bool] | None = None
    ) -> _Value:
        """The *part* remembered for the file's content, or what *make* gives, which is then remembered.

        *valid* says whether a remembered value still holds, when it rests on more than the content.
        """
        found = self.remembered(part, path)
        if found and (valid is None or valid(found[0])):
            return found[0]
        value = make()
        self.keep(part, path, value)
        return value

    def remembered(self, part: str, path: str) -> list:
        """A list with the value of *part* for what the file holds now, or an empty one."""
        if self._stop is not None:
            self._stop()
        row = self._row(part, path)
        content = self._content.get(path)
        return self._value(row[1]) if row and content and row[0] == content else []

    def before(self, part: str, path: str) -> list:
        """As ``remembered``, for whatever the file held when *part* was last kept."""
        row = self._row(part, path)
        return self._value(row[1]) if row else []

    def keep(self, part: str, path: str, value: object) -> None:
        content = self._content.get(path)
        if self._db is None or not content:
            return
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO scan_memory_parts VALUES (?, ?, ?, ?)", (part, path, content, _pack(value))
            )
        except sqlite3.Error as error:
            self._failed(error)
        except RecursionError:  # too deeply nested to store, so it is worked out again each time
            self.forget(part, [path])

    def forget(self, part: str, paths: Iterable[str]) -> None:
        if self._db is None:
            return
        try:
            self._db.executemany("DELETE FROM scan_memory_parts WHERE part = ? AND path = ?", ((part, p) for p in paths))
        except sqlite3.Error as error:
            self._failed(error)

    def _row(self, part: str, path: str) -> tuple[bytes, bytes] | None:
        if self._db is None:
            return None
        try:
            return self._db.execute(
                "SELECT content, value FROM scan_memory_parts WHERE part = ? AND path = ?", (part, path)
            ).fetchone()
        except sqlite3.Error as error:
            self._failed(error)
            return None

    def _value(self, stored: bytes) -> list:
        try:
            return [_unpack(stored)]
        except Exception as error:  # noqa: BLE001 - whatever a damaged value raises, the file is read instead
            logger.warning("Scan memory held an unreadable value: %s", error)
            return []


def reach(starts: Iterable[str], next_of: Callable[[str], Iterable[str]]) -> set[str]:
    """*starts* and everything they lead to."""
    seen = set(starts)
    stack = list(seen)
    while stack:
        for found in next_of(stack.pop()):
            if found not in seen:
                seen.add(found)
                stack.append(found)
    return seen


def reversed_links(links: Iterator[tuple[str, Iterable[str]]]) -> dict[str, list[str]]:
    back: dict[str, list[str]] = {}
    for source, targets in links:
        for target in targets:
            back.setdefault(target, []).append(source)
    return back


#: A background fill lets go of the memory within seconds once another scan of the project begins.
#: Reading every file of a large project takes many minutes, so waiting this long is the better deal.
_WAIT_S = 30.0


def memory_of(
    root: str | Path, *, fresh: bool = False, wait_s: float = _WAIT_S, stop: Callable[[], None] | None = None
) -> ScanMemory:
    """The memory this server keeps of the project at *root*."""
    return ScanMemory(memory_file(state_dir(), Path(root)), fresh=fresh, wait_s=wait_s, stop=stop)


def memory_file(state: Path, root: Path) -> Path:
    """Where the memory of the project at *root* is kept."""
    name = hashlib.blake2b(str(root.resolve()).encode("utf-8", "surrogatepass"), digest_size=12).hexdigest()
    return state / "scan-memory" / f"{name}.sqlite3"
