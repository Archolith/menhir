"""File-state helpers for the embedded FalkorDB write log (an append-only log beside the RDB).

For a store at ``x.rdb`` the log is the folder ``x.rdb.aof`` (LOG). A marker file inside it (MARKER),
written by Menhir, is the only authority for reading the log; presence, times and sizes never are.

    LOG absent                -> closed cleanly or never logged: the RDB wins
    LOG present, no MARKER    -> first build did not finish, or a retired log was half removed:
                                 the RDB wins and the log is deleted
    LOG present, MARKER       -> the owner died or its last save failed: the LOG wins

The server must never start with ``appendonly yes`` unless MARKER exists: with no complete log it
opens an EMPTY graph and the next clean shutdown overwrites the good RDB with it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shlex
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from redis import Redis

logger = logging.getLogger(__name__)

MARKER_NAME = "menhir-write-log.json"

#: Seconds a leftover server may answer LOADING before it is given up on.
LEFTOVER_LOAD_WAIT_S = 300.0
#: Seconds the embedded server may take to start, so a long load is not cut off.
SERVER_START_TIMEOUT_S = 300
#: Seconds to wait for the first log build.
LOG_BUILD_WAIT_S = 3600.0
#: Seconds to wait for a stopped server's process and socket to go.
EXIT_WAIT_S = 60.0
#: Seconds a copy waits for a dying server's socket to close before calling the server alive.
SETTLE_WAIT_S = 5.0

_NO_SPACE = "check that there is free disk space for a second copy of the data"


class WriteLogError(RuntimeError):
    """The write log could not be made ready; the RDB is untouched."""


class WriteLogStoreMissing(ValueError):
    """A write log with a marker exists but the RDB beside it is gone."""


class LeftoverServerError(RuntimeError):
    """A server left by a stopped owner still has the store and could not be stopped."""


# --- paths -----------------------------------------------------------------------------------


def log_path(path: Path) -> Path:
    return path.with_name(path.name + ".aof")


def marker_path(path: Path) -> Path:
    return log_path(path) / MARKER_NAME


def has_log(path: Path) -> bool:
    return log_path(path).exists()


def has_marker(path: Path) -> bool:
    return marker_path(path).is_file()


def config_quote(value: str) -> str:
    """Quote *value* for a valkey config file: double quotes, with backslash escapes."""
    out = ['"']
    for char in value:
        if char in '"\\':
            out.append("\\" + char)
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\x{ord(char):02x}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def server_config(path: Path, *, recover: bool) -> dict[str, str]:
    """Extra server settings: this store's own log folder, and the log on only when recovering."""
    config = {"appenddirname": config_quote(log_path(path).name), "appendfsync": "everysec"}
    if recover:
        config["appendonly"] = "yes"
        # No periodic save during recovery: one started right after a long load makes the
        # recovery's own SAVE fail. ``restore_periodic_saves`` turns them on again.
        config["save"] = '""'
    return config


def restore_periodic_saves(client: Redis) -> None:
    """Put back redislite's save schedule, which ``server_config`` leaves out when recovering."""
    from redislite.configuration import DEFAULT_REDIS_SETTINGS

    client.config_set("save", " ".join(DEFAULT_REDIS_SETTINGS["save"]))


def allow_long_start() -> None:
    """Let redislite wait up to ``SERVER_START_TIMEOUT_S`` for a server to start and load.

    redislite reads ``start_timeout`` from the class (its constructor takes no such argument),
    and uses it in ``range()``, so it must be an int.
    """
    try:
        from redislite import client as redislite_client
    except ImportError:
        return
    mixin = getattr(redislite_client, "RedisMixin", None)
    if mixin is not None and getattr(mixin, "start_timeout", 0) < SERVER_START_TIMEOUT_S:
        mixin.start_timeout = SERVER_START_TIMEOUT_S


# --- file helpers ----------------------------------------------------------------------------


def fsync_dir(directory: Path) -> None:
    """Make a rename or removal in *directory* durable (a no-op where folders cannot be opened)."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_marker(path: Path) -> None:
    """Write MARKER durably: temp file, fsync, rename, fsync the folder."""
    marker = marker_path(path)
    temp = marker.with_name(marker.name + ".tmp")
    payload = json.dumps({"version": 1, "store": path.name, "written_at": time.time()})
    with temp.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(marker)
    fsync_dir(marker.parent)
    fsync_dir(marker.parent.parent)


def remove_log(path: Path) -> None:
    log = log_path(path)
    if log.is_dir() and not log.is_symlink():
        shutil.rmtree(log)
    else:
        log.unlink(missing_ok=True)
    fsync_dir(log.parent)


def retire_log(path: Path) -> None:
    """Remove MARKER (durably) and then LOG. Only for a store whose final save is on disk."""
    marker_path(path).unlink(missing_ok=True)
    fsync_dir(log_path(path))
    remove_log(path)


def file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size)


def missing_store_error(path: Path) -> WriteLogStoreMissing:
    return WriteLogStoreMissing(
        f"the write log {log_path(path)} exists but the store file {path} is missing. "
        f"Either put {path.name} back, or remove the folder {log_path(path)} to start empty."
    )


class WriteLogDamaged(ValueError):
    """A marked write log folder has no usable manifest or lacks a file the manifest lists."""


MANIFEST_NAME = "appendonly.aof.manifest"


def _data_file_problem(file: Path, kind: str) -> str | None:
    if not file.is_file():
        return f"the file {file.name} listed in its manifest is missing"
    if kind == "b" and not file.stat().st_size:
        return f"the base file {file.name} is empty"
    return None


def check_log_manifest(path: Path) -> None:
    """Refuse (changing nothing) unless LOG has a non-empty manifest and the files it needs.

    Without a manifest the server opens an EMPTY graph and the next clean close overwrites the
    good RDB; an empty base file does the same. Files of type b (base) and i (incremental) must
    exist, and a base must have content; type h (history) may be missing.
    """
    folder = log_path(path)
    problem = None
    lines: list[str] = []
    try:
        lines = [ln for ln in (folder / MANIFEST_NAME).read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, UnicodeDecodeError) as exc:
        problem = f"its manifest {MANIFEST_NAME} cannot be read ({exc})"
    if problem is None and not lines:
        problem = f"its manifest {MANIFEST_NAME} is empty"
    listed = 0
    for line in lines:
        if problem:
            break
        try:
            words = shlex.split(line)
        except ValueError:
            problem = f"its manifest has an unreadable line: {line!r}"
            break
        fields = dict(zip(words[0::2], words[1::2], strict=False))
        name, kind = fields.get("file"), fields.get("type")
        if name and kind in ("b", "i"):
            listed += 1
            problem = _data_file_problem(folder / name, kind)
    if problem is None and not listed:
        problem = f"its manifest {MANIFEST_NAME} lists no data files"
    if problem:
        raise WriteLogDamaged(
            f"the write log {folder} cannot be used: {problem}. The data files were not changed. Either restore "
            f"the folder {folder.name}, or remove it to use the last saved {path.name}."
        )


def prepare_open(path: Path) -> bool:
    """Decide which file wins before a server starts; True means start from the log.

    Raises when MARKER exists and the RDB does not (a person removed it): the old data is
    neither resurrected nor discarded.
    """
    if has_marker(path):
        if not path.is_file():
            raise missing_store_error(path)
        check_log_manifest(path)
        return True
    if has_log(path):
        logger.warning("removing the unfinished write log %s; the RDB %s is used", log_path(path), path)
        remove_log(path)
    return False


def log_content_sha256(path: Path) -> str:
    """Hash the RDB, then each log file in name order as its name and bytes, without MARKER."""
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as rdb:
        for block in iter(lambda: rdb.read(1 << 20), b""):
            digest.update(block)
    folder = log_path(path)
    for item in sorted(p for p in folder.rglob("*") if p.is_file()):
        name = item.relative_to(folder).as_posix()
        if name in (MARKER_NAME, MARKER_NAME + ".tmp"):
            continue
        digest.update(b"\0" + name.encode("utf-8") + b"\0")
        with item.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    return digest.hexdigest()


def copy_log(path: Path, destination: Path) -> None:
    """Copy LOG with its MARKER, written last, to the destination store's own LOG."""
    check_log_manifest(path)
    target = log_path(destination)
    shutil.copytree(
        log_path(path), target, ignore=shutil.ignore_patterns(MARKER_NAME, MARKER_NAME + ".tmp")
    )
    write_marker(destination)


# --- the first build -------------------------------------------------------------------------


def _persistence(client: Redis) -> dict[str, Any]:
    return dict(client.info("persistence"))


def _wait_for_log_build(client: Redis, *, wait_s: float = LOG_BUILD_WAIT_S) -> dict[str, Any]:
    deadline = time.monotonic() + wait_s
    while True:
        info = _persistence(client)
        if str(info.get("aof_last_bgrewrite_status")) == "err":
            raise WriteLogError("the server reported that the log build failed")
        if not int(info.get("aof_rewrite_in_progress", 0)) and not int(
            info.get("aof_rewrite_scheduled", 0)
        ):
            return info
        if time.monotonic() >= deadline:
            raise WriteLogError("the write log did not finish building in time")
        time.sleep(0.05)


def start_log(client: Redis, path: Path) -> None:
    """Build the log on a running server and write MARKER; raise (RDB intact) on any failure.

    Order matters: the RDB is saved first if there is none (MARKER means it was saved), the
    server turns the log on and builds it in the background, and MARKER is written only
    after the build reported ok with the log enabled.
    """
    try:
        if not path.exists():
            client.save()
        client.config_set("appendonly", "yes")
        info = _wait_for_log_build(client)
        if str(info.get("aof_last_bgrewrite_status")) != "ok" or int(info.get("aof_enabled", 0)) != 1:
            raise WriteLogError(
                "the write log could not be built "
                f"(status {info.get('aof_last_bgrewrite_status')}, enabled {info.get('aof_enabled')})"
            )
        write_marker(path)
    except Exception as exc:
        raise WriteLogError(f"the write log for {path} could not be started: {exc}; {_NO_SPACE}") from exc


# --- a server left by a dead owner -----------------------------------------------------------
#
# The registry names the next server's socket BEFORE that server starts (``claim_server``), so an
# owner killed at any point leaves a record of the server it may have started. The socket's folder
# is private to one start: once it is moved away, a server that has not opened its socket yet
# cannot, and exits without loading or saving (``_fence_claim``).

SOCKET_DIR_PREFIX = "menhir-falkor-"
#: Seconds for a server that has created its socket file to start listening on it.
LISTEN_WAIT_S = 0.2


@dataclass(frozen=True)
class Leftover:
    socket_path: str
    registry: Path
    pidfile: str


def _settings_file(path: Path) -> Path:
    return path.with_name(path.name + ".settings")


def _read_registry(path: Path) -> dict[str, Any] | None:
    """The redislite registry; None only when the file is missing (no server was ever recorded).

    redislite writes it with a plain open() and json.dump() just after the server starts, so an
    owner killed in that moment can leave it half written. Guessing "no server" from a damaged
    file could start a second server on a store the first still has open, so it raises.
    """
    settings = _settings_file(path)
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        data = exc
    if not isinstance(data, dict):
        detail = f"{type(data).__name__}: {data}" if isinstance(data, Exception) else "not a JSON object"
        raise LeftoverServerError(
            f"the server registry {settings} for the store {path} cannot be read ({detail}), so it is "
            f"not known whether a server still uses the store. Check that no valkey-server is using "
            f"{path.name}, then remove {settings}; no file was changed."
        )
    return data


def claim_server(path: Path) -> str:
    """Record the socket the next server will use, before it starts; return the socket path.

    Call only under the store lock and after ``stop_leftover``: it replaces the old record.
    """
    socket_path = str(Path(tempfile.mkdtemp(prefix=SOCKET_DIR_PREFIX)) / "s")
    record = {"pidfile": "", "unixsocket": socket_path, "dbdir": str(path.parent), "dbfilename": path.name}
    settings = _settings_file(path)
    temp = settings.with_name(settings.name + ".tmp")
    temp.write_text(json.dumps(record), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(settings)
    return socket_path


def drop_socket_dir(socket_path: str | None) -> None:
    """Remove a stopped server's socket folder; one that still holds a socket file is kept."""
    if socket_path and Path(socket_path).parent.name.startswith(SOCKET_DIR_PREFIX):
        with contextlib.suppress(OSError):
            Path(socket_path).parent.rmdir()


def _fence_claim(path: Path) -> bool:
    """Stop a recorded server that is not up yet from ever starting; False if it is up after all."""
    data = _read_registry(path) or {}
    if (data.get("dbdir"), data.get("dbfilename")) != (str(path.parent), path.name):
        return True  # copied from another store: that store's server is not ours to stop
    sock = Path(str(data.get("unixsocket") or ""))
    folder = sock.parent
    if not folder.name.startswith(SOCKET_DIR_PREFIX):
        return True
    fenced = folder.with_name(folder.name + ".old")
    try:
        folder.rename(fenced)
    except FileNotFoundError:
        return True
    moved = fenced / sock.name
    if moved.exists():
        time.sleep(LISTEN_WAIT_S)
        if socket_state(str(moved)) != GONE:
            fenced.rename(folder)
            return False
    shutil.rmtree(fenced, ignore_errors=True)
    return True


ACCEPTS = "accepts"
GONE = "gone"
UNKNOWN = "unknown"


def socket_state(socket_path: str) -> str:
    """ACCEPTS, GONE (file missing or connection refused) or UNKNOWN (anything else)."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        return GONE  # no unix sockets here (Windows): redislite cannot have left one
    probe = socket.socket(af_unix, socket.SOCK_STREAM)
    probe.settimeout(2.0)
    try:
        probe.connect(socket_path)
    except (FileNotFoundError, ConnectionRefusedError):
        return GONE
    except OSError:
        return UNKNOWN  # timeout, full backlog, permission: says nothing about the server
    finally:
        probe.close()
    return ACCEPTS


def _socket_gone_within(socket_path: str, wait_s: float = EXIT_WAIT_S) -> bool:
    deadline = time.monotonic() + wait_s
    while True:
        if socket_state(socket_path) == GONE:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def find_leftover(path: Path, *, settle_s: float = 0.0) -> Leftover | None:
    """The server a stopped owner left, if its recorded unix socket still accepts connections.

    A killed server's socket accepts for a few ms more; *settle_s* waits for it to close.
    """
    data = _read_registry(path)
    socket_path = data.get("unixsocket") if data else None
    if not isinstance(socket_path, str) or not socket_path:
        return None
    if settle_s and _socket_gone_within(socket_path, settle_s):
        return None
    state = socket_state(socket_path)
    if state == GONE:
        return None
    if state == UNKNOWN:
        raise LeftoverServerError(
            f"it is not known whether the server using the socket {socket_path} for the store {path} "
            "still runs (the connection test was inconclusive); no file was changed. Check that no "
            "valkey-server is using the store, then start Menhir again."
        )
    return Leftover(socket_path, _settings_file(path), str(data.get("pidfile") or ""))


def leftover_alive_error(path: Path) -> ValueError:
    return ValueError(
        f"a server left by a stopped Menhir still has the store {path} open; "
        "start Menhir once so it can close the store, then try again"
    )


def _serves(client: Redis, path: Path) -> bool:
    """Whether the server has *path* open; a copied registry names another store's server."""
    config = client.config_get("dir", "dbfilename")
    try:
        same_dir = os.path.samefile(config["dir"], path.parent)
    except FileNotFoundError:
        return False
    return same_dir and config["dbfilename"] == path.name


def _server_pid(client: Redis) -> int:
    return int(client.info("server")["process_id"])


def _wait_while_loading(client: Redis, wait_s: float) -> None:
    from redis.exceptions import BusyLoadingError

    deadline = time.monotonic() + wait_s
    while True:
        try:
            client.ping()
            return
        except BusyLoadingError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def process_gone(pid: int, *, wait_s: float = EXIT_WAIT_S) -> bool:
    """Wait for *pid* to exit or become a zombie.

    Not enough alone: a killed server reads as a zombie while its other threads still hold the
    socket for a few ms, so callers also check that the socket is gone.
    """
    import psutil

    deadline = time.monotonic() + wait_s
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _forget_leftover(leftover: Leftover) -> None:
    """Remove the dead server's registry file and its redislite temp folder."""
    pidfile = Path(leftover.pidfile) if leftover.pidfile else None
    if pidfile is not None and pidfile.name == "redis.pid" and (pidfile.parent / "redis.config").is_file():
        shutil.rmtree(pidfile.parent, ignore_errors=True)
    drop_socket_dir(leftover.socket_path)
    with contextlib.suppress(OSError):
        leftover.registry.unlink()


def stop_leftover(path: Path) -> None:
    """Stop a live server left by a dead owner, with SAVE and without FORCE; never kill it.

    Waits while it loads or builds its first log (it refuses to exit during that), then
    SHUTDOWN SAVE and waits for the process and socket to go. If it cannot be stopped, raises
    and touches no file. A dead server's registry stays until ``claim_server`` replaces it.
    """
    leftover = find_leftover(path)
    if leftover is None and not _fence_claim(path):
        leftover = find_leftover(path)
    if leftover is None:
        return
    import redis

    client = redis.Redis(
        unix_socket_path=leftover.socket_path, socket_timeout=None, decode_responses=True
    )
    pid: int | None = None
    try:
        try:
            _wait_while_loading(client, LEFTOVER_LOAD_WAIT_S)
            if not _serves(client, path):
                return
            pid = _server_pid(client)
            with contextlib.suppress(WriteLogError):
                _wait_for_log_build(client)
            client.shutdown(save=True)
        except redis.exceptions.ConnectionError:
            pass  # success closes the connection; a lost one is judged by the checks below
        if pid is not None and not process_gone(pid):
            raise LeftoverServerError("the process did not exit")
        if not _socket_gone_within(leftover.socket_path):
            raise LeftoverServerError("the socket still answers")
    except Exception as exc:
        who = f"process {pid}" if pid is not None else f"the valkey-server using the socket {leftover.socket_path}"
        raise LeftoverServerError(
            f"a server left by a stopped Menhir still has the store {path} open and could not be "
            f"stopped ({type(exc).__name__}: {exc}); no file was changed. Stop {who} by hand, "
            "then start Menhir again."
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            client.close()
    _forget_leftover(leftover)


# --- close -----------------------------------------------------------------------------------


def periodic_save_off(client: Redis) -> str:
    """Stop periodic saves (so none can change the RDB under the final save); return the old value."""
    previous = client.config_get("save").get("save", "")
    client.config_set("save", "")
    return previous


def periodic_save_restore(client: Redis, previous: str) -> None:
    with contextlib.suppress(Exception):
        client.config_set("save", previous)


def shutdown_saved(client: Redis) -> bool:
    """SHUTDOWN SAVE without FORCE; True only if the server reported success and exited."""
    import redis

    try:
        pid = _server_pid(client)
    except Exception:
        return False
    try:
        client.shutdown(save=True)
    except redis.exceptions.ConnectionError:
        pass  # success closes the connection
    except redis.exceptions.RedisError:
        return False
    if not process_gone(pid):
        return False
    socket_path = getattr(client.connection_pool, "connection_kwargs", {}).get("path")
    return not socket_path or _socket_gone_within(str(socket_path))


def retire_after_shutdown(path: Path, before: tuple[int, int, int] | None, saved: bool) -> None:
    """Retire LOG only when the final save succeeded, changed the RDB, and the server is gone.

    Any problem keeps LOG and MARKER, and the next open recovers from them. Never raises.
    """
    try:
        after = file_signature(path)
        if not saved or after is None or after == before:
            logger.warning("keeping the write log %s: the final save could not be confirmed", log_path(path))
            return
        retire_log(path)
    except Exception:
        logger.warning("could not remove the write log %s; the next open recovers from it", log_path(path), exc_info=True)


def finish_redislite_cleanup(client: Redis, redis_dir: str | None, registry: str | None) -> None:
    """What redislite leaves undone when the server is already gone: its temp folder and registry."""
    with contextlib.suppress(Exception):
        client.connection_pool.disconnect()
    if redis_dir and os.path.isdir(redis_dir):
        shutil.rmtree(redis_dir, ignore_errors=True)
    if registry:
        with contextlib.suppress(OSError):
            os.remove(registry)
