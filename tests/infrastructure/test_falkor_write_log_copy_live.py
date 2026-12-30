"""Live checks that a crashed store's write log travels with every copy and never under a live server.

A crash leaves the last writes only in the store's write log (LOG with MARKER beside the ``.rdb``).
Each test drives the real embedded engine: it builds such a crashed store, then checks that frozen
copies, store copies, read-only snapshots and a published store all see those log-only writes and
leave the source alone; that a log without its ``.rdb`` refuses to open or copy; that a second
crash keeps both sessions; that ``write_log=False`` builds no log yet still recovers one; that a
failed first build keeps the ``.rdb``; that a server left by a dead owner keeps the files; that a
damaged log manifest refuses to open or copy and touches no file; and that a read-only replay
hashes the same on every run.
"""

from __future__ import annotations

import hashlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import falkor_write_log
from menhir.infrastructure.falkor import (
    FalkorLiteRepository,
    initialize_embedded_snapshot,
    open_embedded_snapshot,
)
from menhir.infrastructure.falkor_write_log import (
    MANIFEST_NAME,
    WriteLogDamaged,
    WriteLogError,
    WriteLogStoreMissing,
    has_log,
    has_marker,
    log_content_sha256,
    log_path,
    marker_path,
)
from menhir.infrastructure.graph_backend import (
    copy_embedded_store,
    embedded_snapshot_sha256,
)
from tests._temp_cleanup import remove_test_dir

pytestmark = pytest.mark.online

_DATABASE = "menhir_test"
#: ``open_embedded_snapshot`` reads the repository's default graph, so its store is written there.
_EMBEDDED_DATABASE = "menhir"

#: Seconds to wait for a killed process to be gone (a zombie no longer holds the socket or a lock).
_EXIT_WAIT_S = 10.0
#: Seconds the child owner process may take to start its server and print the pids.
_REPORT_WAIT_S = 60.0

#: Runs in its own process: opens the store, writes, prints the pids as one JSON line, then waits.
_CHILD_SCRIPT = '''\
"""Child owner process for the leftover-server test: the test kills it with SIGKILL."""
import json
import os
import sys
import time
from pathlib import Path

from menhir.infrastructure.falkor import FalkorLiteRepository


def main() -> None:
    store, database = Path(sys.argv[1]), sys.argv[2]
    repo = FalkorLiteRepository(store, database=database)
    repo.execute("CREATE (:Probe {k: 1})")
    client = repo._get_db().client
    pids = {"server_pid": int(client.pid), "child_pid": os.getpid()}
    print(json.dumps(pids), flush=True)
    time.sleep(120)


if __name__ == "__main__":
    main()
'''


def _require_engine() -> Any:
    """The real embedded FalkorDB engine and psutil, or skip: these checks are Linux only."""
    if sys.platform != "linux":
        pytest.skip("copying the embedded FalkorDB write log is exercised on Linux only")
    pytest.importorskip("redislite.falkordb_client")
    return pytest.importorskip("psutil")


def _process_is_gone(psutil: Any, pid: int, *, timeout_s: float = _EXIT_WAIT_S) -> bool:
    """Wait for *pid* to vanish; a zombie no longer holds the socket, the lock or the files."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _kill_server_pid(psutil: Any, pid: int) -> None:
    """Kill one valkey-server process this test started and wait for it to be gone."""
    try:
        process = psutil.Process(pid)
        if "valkey-server" not in " ".join(process.cmdline()):
            return
        process.kill()
        process.wait(timeout=_EXIT_WAIT_S)
    except psutil.Error:
        return


class _Servers:
    """The embedded servers a test started: cleanup kills survivors and clears redislite's files."""

    def __init__(self, psutil: Any, home: Path) -> None:
        self._psutil = psutil
        self._home = home.resolve()
        self._pids: list[int] = []
        self._dirs: list[Path] = []
        self._registries: list[Path] = []

    def record(self, repo: FalkorLiteRepository) -> None:
        client = repo._get_db().client
        self.add_pid(int(client.pid))
        if client.redis_dir:
            self._dirs.append(Path(client.redis_dir))
        if client.settingregistryfile:
            self._registries.append(Path(client.settingregistryfile))

    def add_pid(self, pid: int) -> None:
        self._pids.append(pid)

    def _servers_in_home(self) -> list[int]:
        """Servers working in this test's folder that no repository recorded (a failed open too)."""
        pids: list[int] = []
        for proc in self._psutil.process_iter(["pid", "name"]):
            try:
                if "valkey-server" not in (proc.info.get("name") or ""):
                    continue
                cwd = Path(proc.cwd())
                if cwd == self._home or self._home in cwd.parents:
                    pids.append(int(proc.info["pid"]))
            except (self._psutil.Error, OSError):
                continue
        return sorted(pids)

    def cleanup(self) -> None:
        strays = self._servers_in_home()
        for pid in [*self._pids, *strays]:
            _kill_server_pid(self._psutil, pid)
        for pid in [*self._pids, *strays]:
            _process_is_gone(self._psutil, pid)
        for directory in self._dirs:
            if directory.exists():
                remove_test_dir(directory)
        for registry in self._registries:
            registry.unlink(missing_ok=True)


def _open(
    path: Path, servers: _Servers, *, write_log: bool = True, database: str = _DATABASE
) -> FalkorLiteRepository:
    """A new owner of the store at *path*, with its server recorded for the finalizer."""
    repo = FalkorLiteRepository(path, database=database, write_log=write_log)
    servers.record(repo)
    return repo


def _server_pid(repo: FalkorLiteRepository) -> int:
    return int(repo._get_db().client.pid)


def _wait_logged(repo: FalkorLiteRepository) -> None:
    """Wait until every write is in the log file; a busy disk can hold them in memory for ~2 s."""
    client = repo._get_db().client
    deadline = time.monotonic() + 30
    while int(client.info("persistence")["aof_buffer_length"]):
        assert time.monotonic() < deadline, "the server never wrote its log buffer"
        time.sleep(0.02)


def _crash(repo: FalkorLiteRepository, psutil: Any) -> int:
    """Kill the embedded server and drop the owner's lock, the way a dying owner would."""
    pid = _server_pid(repo)
    socket_path = repo._get_db().client.connection_pool.connection_kwargs["path"]
    os.kill(pid, signal.SIGKILL)
    assert _process_is_gone(psutil, pid), f"the embedded server {pid} did not die"
    # Its other threads hold the socket for a few ms after it reads as a zombie.
    assert falkor_write_log._socket_gone_within(socket_path, _EXIT_WAIT_S)
    repo._release_file_lock()
    repo._db = None
    return pid


def _write(repo: FalkorLiteRepository, k: int) -> None:
    repo.execute(f"CREATE (:Probe {{k: {k}}})")


def _keys(repo: FalkorLiteRepository) -> list[int]:
    rows = repo.execute("MATCH (n:Probe) RETURN n.k AS k")
    return sorted(int(row["k"]) for row in rows)


def _crashed_store(
    path: Path, servers: _Servers, psutil: Any, *, database: str = _DATABASE
) -> None:
    """A store killed after writes that reached only its log: the ``.rdb`` is saved before them."""
    repo = _open(path, servers, database=database)
    repo.snapshot_store_identity()  # saves the ``.rdb`` here, so the writes below live only in the log
    _write(repo, 1)
    _write(repo, 2)
    _wait_logged(repo)
    _crash(repo, psutil)


def _counted(path: Path, servers: _Servers, *, database: str) -> list[int]:
    """The node keys a quiet open (no log of its own) reads from the store at *path*."""
    opened = _open(path, servers, write_log=False, database=database)
    try:
        return _keys(opened)
    finally:
        opened.close(force=True)


def _digest(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def _log_files(path: Path) -> dict[str, str]:
    log = log_path(path)
    if not log.is_dir():
        return {}
    return {
        str(item.relative_to(log)): _digest(item)
        for item in sorted(log.rglob("*"))
        if item.is_file()
    }


def _store_files(path: Path) -> dict[str, object]:
    """What a copy must leave untouched: the ``.rdb`` bytes, the log's files and the marker."""
    marker = marker_path(path)
    return {
        "rdb": _digest(path) if path.is_file() else None,
        "log": _log_files(path),
        "marker": marker.read_bytes() if marker.is_file() else None,
    }


def _folder_digests(path: Path) -> dict[str, str]:
    """Every file beside the store and in its log folder: relative path -> sha256 of the bytes."""
    root = path.parent
    return {
        item.relative_to(root).as_posix(): _digest(item)
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _manifest_listed(path: Path, *kinds: str) -> Path | None:
    """The first log file of *kinds* (b base, i incremental, h history) the manifest lists."""
    manifest = log_path(path) / MANIFEST_NAME
    if not manifest.is_file():
        return None
    for line in manifest.read_text(encoding="utf-8").splitlines():
        fields = dict(zip(line.split()[0::2], line.split()[1::2], strict=False))
        if fields.get("type") in kinds and fields.get("file"):
            return log_path(path) / fields["file"]
    return None


def _damage_log(path: Path, damage: str) -> None:
    """Break the marked log folder *damage*'s way; MARKER, the ``.rdb`` and the rest stay."""
    manifest = log_path(path) / MANIFEST_NAME
    if damage == "no-manifest":
        manifest.unlink()
        return
    if damage == "empty-manifest":
        manifest.write_text("", encoding="utf-8")
        return
    listed = _manifest_listed(path, "b", "i")
    assert listed is not None and listed.is_file(), f"{damage}: the manifest lists no such file"
    listed.unlink()


def _wait_for_report(proc: subprocess.Popen, *, timeout_s: float = _REPORT_WAIT_S) -> dict[str, int]:
    """Read the one JSON line the child owner prints once its store is open."""
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"the child owner printed no pids in {timeout_s} s")
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        if not ready:
            continue
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"the child owner exited with code {proc.returncode} before printing")
        try:
            data = json.loads(line)
        except ValueError:
            continue  # a library printed something before the report line
        return {"server_pid": int(data["server_pid"]), "child_pid": int(data["child_pid"])}


def test_a_copy_of_a_crashed_store_carries_the_log_only_writes(tmp_path: Path) -> None:
    """T9: frozen, copied, read-only and published stores all include the log-only writes."""
    psutil = _require_engine()
    path = tmp_path / "crashed.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        _crashed_store(path, servers, psutil, database=_EMBEDDED_DATABASE)
        before = _store_files(path)
        assert has_marker(path) and has_log(path)

        frozen = tmp_path / "frozen" / "copy.rdb"
        frozen.parent.mkdir()
        with FalkorLiteRepository(path, database=_EMBEDDED_DATABASE).frozen_snapshot_copy(frozen):
            pass
        assert has_marker(frozen) and has_log(frozen)
        assert _counted(frozen, servers, database=_EMBEDDED_DATABASE) == [1, 2]

        copied = tmp_path / "copied" / "store.rdb"
        copied.parent.mkdir()
        copy_embedded_store(path, copied)
        assert has_marker(copied) and has_log(copied)
        assert _counted(copied, servers, database=_EMBEDDED_DATABASE) == [1, 2]

        with open_embedded_snapshot(path, read_only=True) as snapshot:
            assert _keys(snapshot) == [1, 2]

        published = tmp_path / "published" / "new.rdb"
        published.parent.mkdir()
        initialize_embedded_snapshot(published, source=path)
        assert not has_log(published) and not has_marker(published)
        assert _counted(published, servers, database=_EMBEDDED_DATABASE) == [1, 2]

        assert _store_files(path) == before
    finally:
        servers.cleanup()


def test_a_log_whose_rdb_is_gone_refuses_to_open_and_to_copy(tmp_path: Path) -> None:
    """T10: MARKER present and the ``.rdb`` gone: open and frozen copy refuse and touch no file."""
    psutil = _require_engine()
    path = tmp_path / "orphan.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        _crashed_store(path, servers, psutil)
        path.unlink()
        before = _store_files(path)
        assert has_marker(path) and has_log(path) and before["rdb"] is None

        repo = FalkorLiteRepository(path, database=_DATABASE)
        with pytest.raises(WriteLogStoreMissing) as opened:
            repo.execute("RETURN 1 AS ok")
        assert isinstance(opened.value, ValueError)
        assert str(log_path(path)) in str(opened.value)
        assert repo._lock_fd is None
        assert _store_files(path) == before

        dest = tmp_path / "copy" / "orphan.rdb"
        dest.parent.mkdir()
        copier = FalkorLiteRepository(path, database=_DATABASE)
        with pytest.raises(WriteLogStoreMissing) as copied:
            with copier.frozen_snapshot_copy(dest):
                pass
        assert str(log_path(path)) in str(copied.value)
        assert copier._lock_fd is None
        assert not dest.exists()
        assert _store_files(path) == before
    finally:
        servers.cleanup()


def test_a_second_crash_keeps_both_sessions_writes(tmp_path: Path) -> None:
    """T11: a recovering open keeps the log, so a second crash loses neither session's writes."""
    psutil = _require_engine()
    path = tmp_path / "twice.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        _crashed_store(path, servers, psutil)

        second = _open(path, servers)
        assert _keys(second) == [1, 2]
        _write(second, 3)
        _write(second, 4)
        _wait_logged(second)
        _crash(second, psutil)
        assert has_marker(path)

        third = _open(path, servers)
        assert _keys(third) == [1, 2, 3, 4]
        third.close()
        assert not has_log(path)
        assert _counted(path, servers, database=_DATABASE) == [1, 2, 3, 4]
    finally:
        servers.cleanup()


def test_a_store_without_a_log_keeps_none_and_still_recovers_one(tmp_path: Path) -> None:
    """T12: ``write_log=False`` builds no log, yet still recovers a crashed store's log."""
    psutil = _require_engine()
    fresh = tmp_path / "fresh.rdb"
    crashed = tmp_path / "recovered.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        quiet = _open(fresh, servers, write_log=False)
        _write(quiet, 1)
        assert not has_log(fresh) and not has_marker(fresh)
        quiet.close()
        assert not has_log(fresh) and not has_marker(fresh)
        assert _counted(fresh, servers, database=_DATABASE) == [1]

        _crashed_store(crashed, servers, psutil)
        assert has_marker(crashed)
        recovering = _open(crashed, servers, write_log=False)
        assert _keys(recovering) == [1, 2]
        recovering.close()
        assert not has_log(crashed) and not has_marker(crashed)
        assert _counted(crashed, servers, database=_DATABASE) == [1, 2]
    finally:
        servers.cleanup()


def test_a_failed_first_log_build_keeps_the_rdb_and_leaves_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T13: a log build reporting failure refuses to open, keeps the ``.rdb`` and frees the lock."""
    psutil = _require_engine()
    path = tmp_path / "seeded.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        seeded = _open(path, servers, write_log=False)
        _write(seeded, 1)
        seeded.close()

        real_persistence = falkor_write_log._persistence

        def failing_persistence(client: Any) -> dict[str, Any]:
            info = dict(real_persistence(client))
            info["aof_last_bgrewrite_status"] = "err"
            return info

        monkeypatch.setattr(falkor_write_log, "_persistence", failing_persistence)
        repo = FalkorLiteRepository(path, database=_DATABASE)
        with pytest.raises(WriteLogError) as failed:
            repo.execute("RETURN 1 AS ok")
        assert "disk space" in str(failed.value)
        assert not has_marker(path)
        assert repo._lock_fd is None
        assert repo._db is None

        # redislite's close saves the unchanged store again, so only the RDB's header bytes move;
        # the seeded node must still be what a store opened from these bytes holds.
        alone = tmp_path / "alone" / "seeded.rdb"
        alone.parent.mkdir()
        shutil.copyfile(path, alone)
        assert _counted(alone, servers, database=_DATABASE) == [1]

        monkeypatch.undo()
        assert _counted(path, servers, database=_DATABASE) == [1]
    finally:
        servers.cleanup()


def test_a_leftover_server_keeps_the_store_and_refuses_a_copy(tmp_path: Path) -> None:
    """T14: while the server of a killed owner runs, a frozen copy refuses and no file changes."""
    psutil = _require_engine()
    path = tmp_path / "leftover.rdb"
    script = tmp_path / "owner_child.py"
    script.write_text(_CHILD_SCRIPT, encoding="utf-8")
    server_pid: int | None = None
    child: subprocess.Popen | None = None
    try:
        child = subprocess.Popen(
            [sys.executable, str(script), str(path), _DATABASE],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        pids = _wait_for_report(child)
        server_pid = pids["server_pid"]
        os.kill(pids["child_pid"], signal.SIGKILL)
        child.wait(timeout=_EXIT_WAIT_S)
        child = None
        assert psutil.pid_exists(server_pid), "the daemon server died with its owner"

        registry = path.with_name(path.name + ".settings")
        assert json.loads(registry.read_text(encoding="utf-8"))["unixsocket"]

        dest = tmp_path / "frozen" / "copy.rdb"
        dest.parent.mkdir()
        listing = sorted(item.name for item in tmp_path.iterdir())
        rdb = path.read_bytes()

        copier = FalkorLiteRepository(path)
        with pytest.raises(ValueError, match="start Menhir") as refused:
            with copier.frozen_snapshot_copy(dest):
                pass
        assert "left by a stopped Menhir" in str(refused.value)
        assert psutil.pid_exists(server_pid), "the frozen copy stopped the leftover server"
        assert sorted(item.name for item in tmp_path.iterdir()) == listing
        assert path.read_bytes() == rdb
        assert not dest.exists()
        assert copier._lock_fd is None
    finally:
        if child is not None:
            child.kill()
            child.wait(timeout=_EXIT_WAIT_S)
        if server_pid is not None:
            _kill_server_pid(psutil, server_pid)


@pytest.mark.parametrize("damage", ["no-manifest", "empty-manifest", "missing-listed-file"])
def test_a_damaged_log_manifest_refuses_to_open_and_to_copy(tmp_path: Path, damage: str) -> None:
    """T15: a marked log with no manifest, an empty one or a listed file gone is refused."""
    psutil = _require_engine()
    path = tmp_path / "damaged.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        _crashed_store(path, servers, psutil)
        _damage_log(path, damage)
        before = _folder_digests(path)
        assert has_marker(path) and has_log(path)

        repo = FalkorLiteRepository(path, database=_DATABASE)
        with pytest.raises(WriteLogDamaged) as opened:
            repo.execute("RETURN 1 AS ok")
        assert isinstance(opened.value, ValueError)
        assert str(log_path(path)) in str(opened.value)
        assert repo._lock_fd is None
        assert _folder_digests(path) == before

        dest = tmp_path / "copy" / "damaged.rdb"
        dest.parent.mkdir()
        copier = FalkorLiteRepository(path, database=_DATABASE)
        with pytest.raises(WriteLogDamaged) as copied:
            with copier.frozen_snapshot_copy(dest):
                pass
        assert str(log_path(path)) in str(copied.value)
        assert copier._lock_fd is None
        assert not dest.exists()
        assert _folder_digests(path) == before
    finally:
        servers.cleanup()


def test_a_read_only_replay_hashes_the_same_on_every_run(tmp_path: Path) -> None:
    """T16: a marked log replays to the source's log hash; a store with no log to its RDB hash."""
    psutil = _require_engine()
    crashed = tmp_path / "marked.rdb"
    clean = tmp_path / "clean.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        _crashed_store(crashed, servers, psutil, database=_EMBEDDED_DATABASE)
        assert has_marker(crashed)
        expected = log_content_sha256(crashed)
        hashes: list[str] = []
        for _ in range(2):
            with open_embedded_snapshot(crashed, read_only=True) as replay:
                assert _keys(replay) == [1, 2]
                hashes.append(embedded_snapshot_sha256(replay))
        assert hashes == [expected, expected]

        quiet = _open(clean, servers, write_log=False, database=_EMBEDDED_DATABASE)
        quiet.snapshot_store_identity()
        _write(quiet, 1)
        quiet.close()
        assert not has_log(clean) and not has_marker(clean)
        expected_rdb = _digest(clean)
        with open_embedded_snapshot(clean, read_only=True) as replay:
            assert _keys(replay) == [1]
            assert embedded_snapshot_sha256(replay) == expected_rdb
    finally:
        servers.cleanup()


def test_publishing_beside_an_old_write_log_is_refused(tmp_path: Path) -> None:
    """The next open would trust the old log and throw the newly published store away."""
    psutil = _require_engine()
    path = tmp_path / "old.rdb"
    servers = _Servers(psutil, tmp_path)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        _wait_logged(repo)
        _crash(repo, psutil)
        path.unlink()
        before = _store_files(path)
        with pytest.raises(ValueError, match="remove the old write log"):
            initialize_embedded_snapshot(path)
        assert _store_files(path) == before
        assert not path.exists()
    finally:
        servers.cleanup()
