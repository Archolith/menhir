"""Live checks that the embedded FalkorDB store keeps its acknowledged writes across a crash.

The embedded server keeps an append-only write log beside its ``.rdb`` while an owner holds the
store (see ``falkor_write_log``). Each test drives the real engine: write, then kill the server or
the owner process, reopen the store and read the graph back. A clean close leaves everything in the
``.rdb`` alone and removes the log; a crash keeps the log (with its marker) and the next open
recovers from it. A log folder without its marker never wins over the ``.rdb``.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import falkor_write_log
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_write_log import (
    has_log,
    has_marker,
    log_path,
    marker_path,
)
from tests._temp_cleanup import remove_test_dir

pytestmark = pytest.mark.online

_DATABASE = "menhir_test"

#: Seconds for a write to reach the log when the test cannot ask the server.
_SYNC_WAIT_S = 1.5
#: Seconds to wait for a killed process to be gone (a zombie no longer holds the socket or a lock).
_EXIT_WAIT_S = 10.0
#: Seconds the child owner process may take to start the server and report its pids.
_REPORT_WAIT_S = 60.0

#: Runs in its own process: opens the store, writes, reports pids, and waits to be killed.
_CHILD_SCRIPT = '''\
"""Child owner process for the crash tests: the test kills it with SIGKILL."""
import json
import os
import sys
import time
from pathlib import Path

from menhir.infrastructure.falkor import FalkorLiteRepository


def main() -> None:
    store, report, database = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    repo = FalkorLiteRepository(store, database=database)
    for k in (1, 2):
        repo.execute(f"CREATE (:Probe {{k: {k}}})")
    client = repo._get_db().client
    pids = {"server_pid": int(client.pid), "child_pid": os.getpid()}
    report.write_text(json.dumps(pids), encoding="utf-8")
    time.sleep(120)


if __name__ == "__main__":
    main()
'''


def _require_engine() -> Any:
    """The real embedded FalkorDB engine and psutil, or skip: these checks are Linux only."""
    if sys.platform != "linux":
        pytest.skip("the embedded FalkorDB write log is exercised on Linux only")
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


class _Servers:
    """The embedded servers a test started: cleanup kills survivors and clears redislite's files."""

    def __init__(self, psutil: Any) -> None:
        self._psutil = psutil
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

    def cleanup(self) -> None:
        for pid in self._pids:
            self._kill_server(pid)
        for pid in self._pids:
            _process_is_gone(self._psutil, pid)
        for directory in self._dirs:
            if directory.exists():
                remove_test_dir(directory)
        for registry in self._registries:
            registry.unlink(missing_ok=True)

    def _kill_server(self, pid: int) -> None:
        try:
            process = self._psutil.Process(pid)
            if "valkey-server" not in " ".join(process.cmdline()):
                return
            process.kill()
        except self._psutil.Error:
            return


def _open(
    path: Path, servers: _Servers, *, write_log: bool = True
) -> FalkorLiteRepository:
    """A new owner of the store at *path*, with its server recorded for the finalizer."""
    repo = FalkorLiteRepository(path, database=_DATABASE, write_log=write_log)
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
    os.kill(pid, signal.SIGKILL)
    assert _process_is_gone(psutil, pid), f"the embedded server {pid} did not die"
    repo._release_file_lock()
    repo._db = None
    return pid


def _write(repo: FalkorLiteRepository, k: int) -> None:
    repo.execute(f"CREATE (:Probe {{k: {k}}})")


def _keys(repo: FalkorLiteRepository) -> list[int]:
    rows = repo.execute("MATCH (n:Probe) RETURN n.k AS k")
    return sorted(int(row["k"]) for row in rows)


def _stamp(repo: FalkorLiteRepository) -> tuple[str, int]:
    """The values the server generated for the one Stamp node: a UUID and its timestamp."""
    rows = repo.execute("MATCH (n:Stamp) RETURN n.uid AS uid, n.at_ms AS at_ms")
    return str(rows[0]["uid"]), int(rows[0]["at_ms"])


def _valkey_servers_in(directory: Path, psutil: Any) -> list[int]:
    """Pids of the valkey-server processes working in *directory*: a server chdirs to its store."""
    wanted = str(directory.resolve())
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if "valkey-server" not in (proc.info.get("name") or ""):
                continue
            if proc.cwd() == wanted:
                pids.append(int(proc.info["pid"]))
        except psutil.Error:
            continue
    return sorted(pids)


def _wait_for_report(
    report: Path, proc: subprocess.Popen, *, timeout_s: float = _REPORT_WAIT_S
) -> dict[str, int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"the child owner exited early with code {proc.returncode}")
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.05)
            continue
        return {"server_pid": int(data["server_pid"]), "child_pid": int(data["child_pid"])}
    raise AssertionError(f"the child owner reported no pids in {timeout_s} s")


def test_a_crashed_owner_keeps_every_write_including_server_generated_values(
    tmp_path: Path,
) -> None:
    """T1: every write of a killed session, and the UUID and timestamp the server made, come back."""
    psutil = _require_engine()
    path = tmp_path / "generated.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        _write(repo, 2)
        repo.execute("CREATE (:Stamp {uid: randomUUID(), at_ms: timestamp()})")
        stamp = _stamp(repo)
        assert stamp[0] and stamp[1] > 0
        _wait_logged(repo)
        _crash(repo, psutil)

        reopened = _open(path, servers)
        assert _keys(reopened) == [1, 2]
        assert _stamp(reopened) == stamp
        reopened.close()
    finally:
        servers.cleanup()


def test_a_logged_session_keeps_a_seeded_store_and_removes_its_log_on_close(
    tmp_path: Path,
) -> None:
    """T2: an existing ``.rdb`` without a log keeps its data through a logged session."""
    psutil = _require_engine()
    path = tmp_path / "seeded.rdb"
    servers = _Servers(psutil)
    try:
        seeded = _open(path, servers, write_log=False)
        _write(seeded, 1)
        _write(seeded, 2)
        seeded.close()
        assert path.is_file()
        assert not has_log(path)

        logged = _open(path, servers)
        assert _keys(logged) == [1, 2]
        assert has_marker(path)
        _write(logged, 3)
        logged.close()

        assert not path.with_name(path.name + ".aof").exists()
        reopened = _open(path, servers)
        assert _keys(reopened) == [1, 2, 3]
        reopened.close()
    finally:
        servers.cleanup()


def test_a_log_folder_without_a_marker_never_opens_the_store_empty(tmp_path: Path) -> None:
    """T2 trap: a log folder with no marker is discarded; the ``.rdb`` data stays."""
    psutil = _require_engine()
    path = tmp_path / "trap.rdb"
    servers = _Servers(psutil)
    try:
        seeded = _open(path, servers, write_log=False)
        _write(seeded, 5)
        seeded.close()

        log = path.with_name(path.name + ".aof")
        log.mkdir()
        (log / "leftover.incr.aof").write_text("a log whose build never finished", encoding="utf-8")
        assert not has_marker(path)

        reopened = _open(path, servers)
        assert _keys(reopened) == [5]
        assert not (log / "leftover.incr.aof").exists()
        reopened.close()
        assert not has_log(path)
    finally:
        servers.cleanup()


def test_a_log_without_its_marker_falls_back_to_the_saved_data(tmp_path: Path) -> None:
    """T3: the saved data opens and the log-only write is lost when the marker is gone."""
    psutil = _require_engine()
    path = tmp_path / "halfbuilt.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        repo.close()  # the .rdb now holds the first write
        assert not has_log(path)

        repo = _open(path, servers)
        assert _keys(repo) == [1]
        _write(repo, 2)
        _wait_logged(repo)
        _crash(repo, psutil)
        assert has_marker(path)
        marker_path(path).unlink()
        assert not has_marker(path)

        reopened = _open(path, servers)
        assert _keys(reopened) == [1]
        assert has_marker(path)  # a fresh log was built from the .rdb
        reopened.close()
        assert not has_log(path)
    finally:
        servers.cleanup()


def test_a_clean_close_leaves_a_store_that_opens_from_the_rdb_alone(tmp_path: Path) -> None:
    """T4: after a clean close the log is gone and a copy of the ``.rdb`` alone has everything."""
    psutil = _require_engine()
    path = tmp_path / "clean.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        for k in (1, 2, 3):
            _write(repo, k)
        repo.close()
        assert not has_log(path)

        alone = tmp_path / "elsewhere" / "copy.rdb"
        alone.parent.mkdir()
        shutil.copyfile(path, alone)
        copied = _open(alone, servers, write_log=False)
        assert _keys(copied) == [1, 2, 3]
        copied.close()
    finally:
        servers.cleanup()


def test_a_torn_last_log_record_costs_only_the_last_write(tmp_path: Path) -> None:
    """T5: a torn tail record is dropped on load and the writes before it are all there."""
    psutil = _require_engine()
    path = tmp_path / "torn.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        _write(repo, 2)
        _wait_logged(repo)
        _crash(repo, psutil)

        incr = max(log_path(path).glob("*.incr.aof"), key=lambda item: item.stat().st_size)
        with incr.open("r+b") as handle:
            handle.truncate(incr.stat().st_size - 5)

        reopened = _open(path, servers)
        assert _keys(reopened) == [1]
        reopened.close()
    finally:
        servers.cleanup()


def test_a_killed_owner_leaves_a_server_whose_writes_the_next_open_keeps(
    tmp_path: Path,
) -> None:
    """T6: the owner process dies, its daemon server keeps running; the next open has all writes."""
    psutil = _require_engine()
    path = tmp_path / "owner.rdb"
    script = tmp_path / "owner_child.py"
    report = tmp_path / "owner_report.json"
    script.write_text(_CHILD_SCRIPT, encoding="utf-8")
    servers = _Servers(psutil)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(script), str(path), str(report), _DATABASE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pids = _wait_for_report(report, proc)
        servers.add_pid(pids["server_pid"])
        time.sleep(_SYNC_WAIT_S)

        os.kill(pids["child_pid"], signal.SIGKILL)
        assert _process_is_gone(psutil, pids["child_pid"]), "the owner process did not die"
        proc.wait(timeout=_EXIT_WAIT_S)
        assert psutil.pid_exists(pids["server_pid"]), "the daemon server died with its owner"

        reopened = _open(path, servers)
        assert _keys(reopened) == [1, 2]
        assert _process_is_gone(psutil, pids["server_pid"]), "the leftover server was not stopped"
        assert _valkey_servers_in(tmp_path, psutil) == [_server_pid(reopened)]
        reopened.close()
    finally:
        servers.cleanup()


@pytest.mark.parametrize("force", [False, True], ids=["non_force", "force"])
def test_a_failed_final_save_keeps_the_log_and_the_next_open_recovers(
    tmp_path: Path, force: bool
) -> None:
    """T7: with the save blocked, LOG and MARKER stay and win over the stale ``.rdb``."""
    psutil = _require_engine()
    path = tmp_path / "unsaved.rdb"
    servers = _Servers(psutil)
    try:
        first = _open(path, servers)
        _write(first, 1)
        first.close()
        stale = tmp_path / "stale.rdb"
        shutil.copyfile(path, stale)  # holds the first write only

        repo = _open(path, servers)
        assert _keys(repo) == [1]
        _write(repo, 2)
        _wait_logged(repo)
        os.unlink(path)  # a non-empty folder of the store's name blocks the save's rename
        os.mkdir(path)
        (path / "in-the-way").write_text("no save can rename over a folder", encoding="utf-8")

        with pytest.raises(Exception):
            repo.close(force=force)
        if not force:
            assert not repo._closed
            _write(repo, 3)
            assert _keys(repo) == [1, 2, 3]
            _wait_logged(repo)
            with pytest.raises(Exception):
                repo.close(force=True)
        assert repo._closed is True
        assert repo._lock_fd is None
        assert has_log(path) and has_marker(path)

        shutil.rmtree(path)
        shutil.copyfile(stale, path)
        reopened = _open(path, servers)
        assert _keys(reopened) == ([1, 2] if force else [1, 2, 3])
        reopened.close()
    finally:
        servers.cleanup()


def test_two_stores_in_one_folder_each_recover_their_own_log(tmp_path: Path) -> None:
    """T8: two stores in one folder keep separate logs and neither loses its own data."""
    psutil = _require_engine()
    first_path = tmp_path / "a.rdb"
    second_path = tmp_path / "b.rdb"
    servers = _Servers(psutil)
    try:
        first = _open(first_path, servers)
        _write(first, 1)
        second = _open(second_path, servers)
        _write(second, 2)
        _wait_logged(first)
        _wait_logged(second)
        assert log_path(first_path) != log_path(second_path)
        _crash(first, psutil)
        _crash(second, psutil)

        back_first = _open(first_path, servers)
        assert _keys(back_first) == [1]
        back_second = _open(second_path, servers)
        assert _keys(back_second) == [2]
        back_first.close()
        back_second.close()
    finally:
        servers.cleanup()


def test_a_store_name_with_a_space_and_a_double_quote_survives_a_crash(tmp_path: Path) -> None:
    """T8: the store's log folder name is quoted into the server config, space and quote included."""
    psutil = _require_engine()
    path = tmp_path / 'a b"c.rdb'
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 7)
        _wait_logged(repo)
        _crash(repo, psutil)
        assert has_marker(path)

        reopened = _open(path, servers)
        assert _keys(reopened) == [7]
        reopened.close()
        assert not has_log(path)
    finally:
        servers.cleanup()


def _crash_and_reopen(path: Path, servers: _Servers, psutil: Any, after_crash: Any) -> None:
    """Crash an owner, let *after_crash(pid, pidfile)* set the scene, then expect a normal open."""
    repo = _open(path, servers)
    _write(repo, 7)
    _wait_logged(repo)
    pidfile = Path(json.loads(Path(f"{path}.settings").read_text(encoding="utf-8"))["pidfile"])
    pid = _crash(repo, psutil)
    after_crash(pid, pidfile)
    reopened = _open(path, servers)
    assert _keys(reopened) == [7]
    reopened.close()
    assert not has_log(path)


def test_a_dead_server_still_listed_as_a_zombie_does_not_block_the_next_open(tmp_path: Path) -> None:
    """Nothing reaps the killed server, as in a container without an init process."""
    psutil = _require_engine()
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    set_child_subreaper = 36
    servers = _Servers(psutil)
    dead: list[int] = []

    def still_a_zombie(pid: int, _pidfile: Path) -> None:
        dead.append(pid)
        assert psutil.Process(pid).status() == psutil.STATUS_ZOMBIE

    assert prctl(set_child_subreaper, 1, 0, 0, 0) == 0  # daemons become our children, never reaped
    try:
        _crash_and_reopen(tmp_path / "graph.rdb", servers, psutil, still_a_zombie)
    finally:
        prctl(set_child_subreaper, 0, 0, 0, 0)
        for pid in dead:
            os.waitpid(pid, 0)
        servers.cleanup()


def test_a_dead_servers_process_id_used_by_another_program_does_not_block_the_next_open(
    tmp_path: Path,
) -> None:
    psutil = _require_engine()
    servers = _Servers(psutil)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    pidfiles: list[Path] = []

    def reuse_pid(_pid: int, pidfile: Path) -> None:
        pidfiles.append(pidfile)
        pidfile.write_text(f"{other.pid}\n", encoding="ascii")

    try:
        _crash_and_reopen(tmp_path / "graph.rdb", servers, psutil, reuse_pid)
        assert other.poll() is None
    finally:
        for pidfile in pidfiles:  # redislite's exit handler kills the process this file names
            pidfile.unlink(missing_ok=True)
        other.kill()
        other.wait()
        servers.cleanup()


def _run_owner(tmp_path: Path, path: Path, patch: str) -> str:
    """Open the store in another process that *patch* makes die part-way; return what it printed."""
    script = tmp_path / "dying_owner.py"
    script.write_text(
        "import json, os, signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "from redislite import client as redislite_client\n"
        "from menhir.infrastructure import falkor_write_log as wl\n"
        "from menhir.infrastructure.falkor import FalkorLiteRepository\n"
        "def die():\n"
        "    sys.stdout.flush()\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        f"{patch}\n"
        "FalkorLiteRepository(Path(sys.argv[1]), database=sys.argv[2]).execute('RETURN 1')\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, str(script), str(path), _DATABASE],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=_REPORT_WAIT_S, check=False,
    )
    assert done.returncode == -signal.SIGKILL
    return done.stdout


def test_an_owner_killed_before_redislite_records_its_server_leaves_only_one_server(
    tmp_path: Path,
) -> None:
    """The next owner stops that server; it must not run beside a second one on the same store."""
    psutil = _require_engine()
    path = tmp_path / "unrecorded.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        repo.close()
        _run_owner(tmp_path, path, "redislite_client.RedisMixin._save_setting_registry = lambda self: die()")
        orphans = _valkey_servers_in(tmp_path, psutil)
        assert len(orphans) == 1
        servers.add_pid(orphans[0])

        repo = _open(path, servers)
        assert _valkey_servers_in(tmp_path, psutil) == [_server_pid(repo)]
        _write(repo, 2)
        repo.close()
        assert _process_is_gone(psutil, orphans[0])
        repo = _open(path, servers)
        assert _keys(repo) == [1, 2]
        repo.close()
    finally:
        servers.cleanup()


def test_a_server_that_starts_after_its_owner_was_replaced_never_comes_up(tmp_path: Path) -> None:
    """The dead owner's server command runs only once the next owner has the store."""
    psutil = _require_engine()
    path = tmp_path / "late.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers)
        _write(repo, 1)
        repo.close()
        printed = _run_owner(
            tmp_path,
            path,
            "redislite_client.subprocess.call = lambda command: (print(json.dumps(command)), die())",
        )
        repo = _open(path, servers)
        subprocess.run(json.loads(printed), stdout=subprocess.DEVNULL, timeout=30, check=False)
        deadline = time.monotonic() + _EXIT_WAIT_S
        while _valkey_servers_in(tmp_path, psutil) != [_server_pid(repo)]:
            assert time.monotonic() < deadline, "a second server runs on the store"
            time.sleep(0.05)
        _write(repo, 2)
        repo.close()
        repo = _open(path, servers)
        assert _keys(repo) == [1, 2]
        repo.close()
    finally:
        servers.cleanup()


def test_an_owner_killed_during_the_first_log_build_does_not_block_the_next_open(
    tmp_path: Path,
) -> None:
    """The server refuses to exit while it builds its first log, so the next open waits for it."""
    psutil = _require_engine()
    path = tmp_path / "building.rdb"
    servers = _Servers(psutil)
    try:
        repo = _open(path, servers, write_log=False)
        _write(repo, 1)
        for k in range(50):
            repo._get_db().client.set(f"key{k}", "value")
        repo.close()
        _run_owner(
            tmp_path,
            path,
            "def start(client, _path):\n"
            "    client.config_set('rdb-key-save-delay', '40000')\n"
            "    client.config_set('appendonly', 'yes')\n"
            "    die()\n"
            "wl.start_log = start",
        )
        for pid in _valkey_servers_in(tmp_path, psutil):
            servers.add_pid(pid)
        repo = _open(path, servers)
        assert _keys(repo) == [1]
        repo.close()
    finally:
        servers.cleanup()


def test_a_long_log_load_does_not_make_the_recovery_save_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load longer than a save interval must not start a background save that blocks our SAVE."""
    psutil = _require_engine()
    path = tmp_path / "slow.rdb"
    servers = _Servers(psutil)
    real = falkor_write_log.server_config
    try:
        repo = _open(path, servers)
        for k in range(5):
            _write(repo, k)
        schedule = repo._get_db().client.config_get("save")
        _wait_logged(repo)
        _crash(repo, psutil)

        def slow_load(store: Path, *, recover: bool) -> dict[str, Any]:
            # One write in one second would start a save here, as 1000 in 15 s do by default.
            config = real(store, recover=recover)
            config.setdefault("save", "1 1")
            return {**config, "key-load-delay": "1500000", "rdb-key-save-delay": "500000"}

        monkeypatch.setattr(falkor_write_log, "server_config", slow_load)
        before = falkor_write_log.file_signature(path)
        repo = _open(path, servers)
        assert _keys(repo) == [0, 1, 2, 3, 4]
        assert falkor_write_log.file_signature(path) != before  # the recovery saved the RDB
        assert repo._get_db().client.config_get("save") == schedule
        repo.close()
    finally:
        servers.cleanup()
