"""Write-log leftover-server handling, without an engine.

Marked online because they need the redis client, which only that CI environment installs.
"""

from __future__ import annotations

import errno
import json
import socket
from pathlib import Path

import pytest

from menhir.infrastructure import falkor_write_log as wl

redis = pytest.importorskip("redis")

pytestmark = [
    pytest.mark.online,
    pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="unix sockets"),
]


class _FakeSocket:
    def __init__(self, error: BaseException | None) -> None:
        self.error = error

    def settimeout(self, _value: float) -> None:
        pass

    def connect(self, _path: str) -> None:
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (None, wl.ACCEPTS),
        (FileNotFoundError(), wl.GONE),
        (ConnectionRefusedError(), wl.GONE),
        (TimeoutError(), wl.UNKNOWN),
        (BlockingIOError(errno.EAGAIN, "again"), wl.UNKNOWN),
        (PermissionError(), wl.UNKNOWN),
    ],
)
def test_socket_state(monkeypatch: pytest.MonkeyPatch, error: BaseException | None, state: str) -> None:
    monkeypatch.setattr(wl.socket, "socket", lambda *_a, **_k: _FakeSocket(error))
    assert wl.socket_state("/x/redis.socket") == state


def _store(tmp_path: Path, registry: str | None) -> Path:
    path = tmp_path / "s.rdb"
    path.write_bytes(b"rdb")
    if registry is not None:
        (tmp_path / "s.rdb.settings").write_text(registry, encoding="utf-8")
    return path


def _registry(sock: str = "/x/redis.socket") -> str:
    return json.dumps({"unixsocket": sock, "pidfile": ""})


def _states(monkeypatch: pytest.MonkeyPatch, *states: str) -> list[str]:
    seen = list(states)
    monkeypatch.setattr(wl, "socket_state", lambda _p: seen.pop(0) if len(seen) > 1 else seen[0])
    return seen


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_missing_registry_means_no_server(tmp_path: Path) -> None:
    assert wl.find_leftover(_store(tmp_path, None)) is None


@pytest.mark.parametrize("text", ["{\"unixsocket\": ", "[1, 2]", "", "\x00\x01"])
def test_a_damaged_registry_raises_and_names_the_file(tmp_path: Path, text: str) -> None:
    path = _store(tmp_path, text)
    before = _tree(tmp_path)
    with pytest.raises(wl.LeftoverServerError, match=r"s\.rdb\.settings"):
        wl.stop_leftover(path)
    assert _tree(tmp_path) == before


def test_an_unknown_socket_raises_and_changes_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _store(tmp_path, _registry())
    before = _tree(tmp_path)
    _states(monkeypatch, wl.UNKNOWN)
    with pytest.raises(wl.LeftoverServerError, match="socket /x/redis.socket"):
        wl.stop_leftover(path)
    with pytest.raises(wl.LeftoverServerError):
        wl.find_leftover(path)
    assert _tree(tmp_path) == before


def test_a_gone_socket_is_no_leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _store(tmp_path, _registry())
    _states(monkeypatch, wl.GONE)
    assert wl.find_leftover(path) is None


def test_a_copy_waits_for_a_dying_servers_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _store(tmp_path, _registry())
    _states(monkeypatch, wl.ACCEPTS, wl.UNKNOWN, wl.GONE)
    assert wl.find_leftover(path, settle_s=5.0) is None


def test_a_copy_still_finds_a_server_that_keeps_answering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _store(tmp_path, _registry())
    _states(monkeypatch, wl.ACCEPTS)
    assert wl.find_leftover(path, settle_s=0.1) is not None


@pytest.mark.parametrize(
    "manifest",
    [b"# nothing\n", b"file appendonly.aof.1.base.rdb seq 1 type h\n", b"\xff\xfe\x00"],
    ids=["no-entries", "history-only", "not-text"],
)
def test_a_manifest_without_data_files_is_refused(tmp_path: Path, manifest: bytes) -> None:
    path = _store(tmp_path, None)
    wl.log_path(path).mkdir()
    (wl.log_path(path) / wl.MANIFEST_NAME).write_bytes(manifest)
    wl.write_marker(path)
    before = _tree(tmp_path)
    with pytest.raises(wl.WriteLogDamaged):
        wl.prepare_open(path)
    assert _tree(tmp_path) == before


def test_a_manifest_naming_an_empty_base_file_is_refused(tmp_path: Path) -> None:
    path = _store(tmp_path, None)
    wl.log_path(path).mkdir()
    (wl.log_path(path) / wl.MANIFEST_NAME).write_text("file a.1.base.rdb seq 1 type b\n", encoding="utf-8")
    (wl.log_path(path) / "a.1.base.rdb").touch()
    wl.write_marker(path)
    before = _tree(tmp_path)
    with pytest.raises(wl.WriteLogDamaged, match="is empty"):
        wl.prepare_open(path)
    assert _tree(tmp_path) == before


class _Client:
    """Fails with a connection error at one step: ping, info or shutdown."""

    def __init__(self, fail_at: str, error: Exception | None = None) -> None:
        self.fail_at = fail_at
        self.error = error or redis.exceptions.ConnectionError("lost")
        self.calls: list[str] = []
        self.config: dict[str, str] = {}

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail_at:
            raise self.error

    def ping(self) -> bool:
        self._step("ping")
        return True

    def info(self, _section: str) -> dict[str, int]:
        self._step("info")
        return {"process_id": 4242}

    def config_get(self, *_names: str) -> dict[str, str]:
        return self.config

    def shutdown(self, save: bool = False) -> None:
        assert save
        self._step("shutdown")

    def close(self) -> None:
        pass


def _stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: _Client,
    states: list[str],
    *,
    process_gone: bool = True,
) -> Path:
    path = _store(tmp_path, _registry())
    client.config = {"dir": str(tmp_path), "dbfilename": path.name}
    monkeypatch.setattr(redis, "Redis", lambda **_k: client)
    monkeypatch.setattr(wl, "process_gone", lambda *_a, **_k: process_gone)
    monkeypatch.setattr(wl, "EXIT_WAIT_S", 0.0)
    monkeypatch.setattr(wl, "_socket_gone_within", lambda p, wait_s=0.0: wl.socket_state(p) == wl.GONE)
    _states(monkeypatch, *states)
    return path


@pytest.mark.parametrize("step", ["ping", "info", "shutdown"])
def test_a_connection_lost_with_the_socket_gone_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    client = _Client(step)
    path = _stop(tmp_path, monkeypatch, client, [wl.ACCEPTS, wl.GONE])
    wl.stop_leftover(path)
    assert not (tmp_path / "s.rdb.settings").exists()  # forgotten after a confirmed stop
    assert path.read_bytes() == b"rdb"


@pytest.mark.parametrize("step", ["ping", "info", "shutdown"])
def test_a_connection_lost_with_the_socket_still_open_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    client = _Client(step)
    path = _stop(tmp_path, monkeypatch, client, [wl.ACCEPTS])
    with pytest.raises(wl.LeftoverServerError, match="by hand"):
        wl.stop_leftover(path)
    assert (tmp_path / "s.rdb.settings").exists()


def test_a_connection_lost_with_the_socket_unknown_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _stop(tmp_path, monkeypatch, _Client("shutdown"), [wl.ACCEPTS, wl.UNKNOWN])
    with pytest.raises(wl.LeftoverServerError):
        wl.stop_leftover(path)
    assert (tmp_path / "s.rdb.settings").exists()


def test_a_refused_shutdown_raises_and_names_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client("shutdown", redis.exceptions.ResponseError("Errors trying to SHUTDOWN"))
    path = _stop(tmp_path, monkeypatch, client, [wl.ACCEPTS, wl.GONE])
    with pytest.raises(wl.LeftoverServerError, match=r"process 4242 by hand, then start Menhir again"):
        wl.stop_leftover(path)


def test_a_copied_registry_never_stops_another_stores_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client("none")
    path = _stop(tmp_path, monkeypatch, client, [wl.ACCEPTS])
    client.config = {"dir": str(tmp_path.parent), "dbfilename": path.name}
    wl.stop_leftover(path)
    assert "shutdown" not in client.calls


def test_an_exit_that_leaves_the_process_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _stop(tmp_path, monkeypatch, _Client("none"), [wl.ACCEPTS, wl.GONE], process_gone=False)
    with pytest.raises(wl.LeftoverServerError):
        wl.stop_leftover(path)


def test_a_save_that_exits_but_leaves_the_socket_keeps_the_log(monkeypatch: pytest.MonkeyPatch) -> None:
    class Pool:
        connection_kwargs = {"path": "/x/redis.socket"}

    class Server(_Client):
        connection_pool = Pool()

    monkeypatch.setattr(wl, "process_gone", lambda *_a, **_k: True)
    monkeypatch.setattr(wl, "_socket_gone_within", lambda *_a, **_k: False)
    assert wl.shutdown_saved(Server("none")) is False  # type: ignore[arg-type]
    monkeypatch.setattr(wl, "_socket_gone_within", lambda *_a, **_k: True)
    assert wl.shutdown_saved(Server("none")) is True  # type: ignore[arg-type]


def _logged_store(tmp_path: Path) -> Path:
    path = _store(tmp_path, None)
    folder = wl.log_path(path)
    folder.mkdir()
    (folder / wl.MANIFEST_NAME).write_text("file a.1.base.rdb seq 1 type b\n", encoding="utf-8")
    (folder / "a.1.base.rdb").write_bytes(b"base")
    wl.write_marker(path)
    return path


@pytest.mark.parametrize("problem", ["save-not-reported", "rdb-unchanged", "rdb-missing"])
def test_the_log_stays_when_the_final_save_is_not_proven(tmp_path: Path, problem: str) -> None:
    """The log may hold the only copy of the last writes."""
    path = _logged_store(tmp_path)
    before = wl.file_signature(path)
    if problem == "save-not-reported":
        path.write_bytes(b"newer rdb")
    if problem == "rdb-missing":
        path.unlink()
    wl.retire_after_shutdown(path, before, saved=problem != "save-not-reported")
    assert wl.has_marker(path)


def test_the_log_goes_once_the_final_save_is_proven(tmp_path: Path) -> None:
    path = _logged_store(tmp_path)
    before = wl.file_signature(path)
    path.write_bytes(b"newer rdb")
    wl.retire_after_shutdown(path, before, saved=True)
    assert not wl.has_log(path)


def test_a_copy_without_a_lock_file_still_takes_the_log(tmp_path: Path) -> None:
    from menhir.infrastructure.graph_backend import copy_embedded_store

    path = _logged_store(tmp_path)
    destination = tmp_path / "copy" / "s.rdb"
    destination.parent.mkdir()
    copy_embedded_store(path, destination)
    assert wl.has_marker(destination)


def test_up_check_reports_a_log_whose_store_file_is_gone(tmp_path: Path) -> None:
    from menhir.cli.up import _copy_store_for_probe

    path = _logged_store(tmp_path)
    path.unlink()
    problem = _copy_store_for_probe(path, tmp_path / "probe.rdb")
    assert problem is not None
    assert "is missing" in problem
