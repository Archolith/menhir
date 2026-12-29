"""Guided Neo4j upgrade: offline tests with a stateful fake docker."""

from __future__ import annotations

import gzip
import io
import json
import os
import random
import re
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from menhir.cli import neo4j_upgrade
from menhir.cli.neo4j_upgrade import (
    NEW_NEO4J_IMAGE,
    ImageClass,
    Run,
    UpgradeEnv,
    check_report,
    classify_image,
    guided_start,
)
from menhir.cli.up import UpError, compose_neo4j_up

pytestmark = [pytest.mark.unit]

_PROJECT = "menhir"
_SERVICE = "neo4j"
_VOLUME = "menhir_neo4j_data"
_CONTAINER_NAME = "menhir-neo4j"
_OLD_IMAGE = "neo4j:5-community"
_OLD_TARBALL = "neo4j-community-5.26.35-unix.tar.gz"
_NEW_TARBALL = "neo4j-community-2026.11.0-unix.tar.gz"
_ZERO_TIME = "0001-01-01T00:00:00Z"
_RUNNING_STARTED = "2026-12-29T11:00:00Z"
_FIXED_NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
_BACKUP_NAME = "menhir-backup-20261229T120000Z"
_OLD_CONTAINER_ID = "old-container"
_NEO4J_5_NAME = "menhir-neo4j-5"
_OLD_CONTAINER_NAME = "menhir-neo4j-old"
_START_BASE = datetime(2026, 12, 29, 13, 0, 0, tzinfo=timezone.utc)
_PROJECT_LABEL = "com.docker.compose.project"
_SERVICE_LABEL = "com.docker.compose.service"
_IMAGE_LINE = re.compile(r"""^\s*image:\s*["']?([^\s"'#]+)""", re.MULTILINE)
_TAR_PAYLOAD = random.Random(0).randbytes(4096)
_COMPOSE_LINES = (
    "services:",
    "  neo4j:",
    "    image: {image}",
    "    container_name: menhir-neo4j",
    "    environment:",
    "      NEO4J_AUTH: neo4j/password",
    "    ports:",
    '      - "7687:7687"',
    "    volumes:",
    "      - neo4j_data:/data",
    "",
    "volumes:",
    "  neo4j_data:",
)


@dataclass(frozen=True)
class _Disk:
    free: int


@dataclass
class FakeMount:
    kind: str = "volume"
    name: str = _VOLUME
    destination: str = "/data"
    source: str = ""


@dataclass
class FakeContainer:
    id: str
    name: str
    running: bool
    exit_code: int
    started_at: str
    tarball: str | None
    project: str = _PROJECT
    service: str = _SERVICE
    mounts: list[FakeMount] = field(default_factory=lambda: [FakeMount()])
    stopping: bool = False


def _completed(
    argv: list[str], returncode: int, *, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _flag_value(argv: list[str], flag: str) -> str:
    if flag not in argv:
        raise AssertionError(f"{flag} is missing from {argv}")
    return argv[argv.index(flag) + 1]


def _mount_source(spec: str) -> str:
    return spec.split(":", 1)[0]


def _tar_gz() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("databases/neo4j/x")
        info.size = len(_TAR_PAYLOAD)
        archive.addfile(info, io.BytesIO(_TAR_PAYLOAD))
    return buffer.getvalue()


@dataclass
class FakeDocker:
    """A stateful docker stand-in: records argv and changes its own state."""

    compose_file: Path
    volumes: dict[str, bool] = field(default_factory=dict)
    containers: dict[str, FakeContainer] = field(default_factory=dict)
    local_images: set[str] = field(default_factory=set)
    calls: list[list[str]] = field(default_factory=list)
    up_calls: list[list[str]] = field(default_factory=list)
    up_images: list[str] = field(default_factory=list)
    pull_fails: bool = False
    tar_exit: int = 0
    truncate_gz: bool = False
    write_error: bool = False
    raise_interrupt: bool = False
    stop_exit_code: int = 143
    up_fails: bool = False
    up_fails_with_created_container: bool = False
    on_tar: Callable[[], None] | None = None
    start_serial: int = 0
    compose_mounts: list[dict[str, object]] | None = None
    probe_result: tuple[int, str] | None = None
    stop_interrupts: bool = False
    start_noop: bool = False
    interrupt_on_start: bool = False

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return self.run(argv, **kwargs)

    def run(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        recorded = list(argv)
        self.calls.append(recorded)
        return self._dispatch(recorded, kwargs)

    def add_container(
        self,
        *,
        cid: str = "c1",
        name: str = _CONTAINER_NAME,
        running: bool = True,
        exit_code: int = 0,
        started_at: str = _RUNNING_STARTED,
        tarball: str | None = _OLD_TARBALL,
        project: str = _PROJECT,
        service: str = _SERVICE,
        mounts: list[FakeMount] | None = None,
    ) -> FakeContainer:
        container = FakeContainer(
            id=cid,
            name=name,
            running=running,
            exit_code=exit_code,
            started_at=started_at,
            tarball=tarball,
            project=project,
            service=service,
            mounts=mounts if mounts is not None else [FakeMount()],
        )
        self.containers[cid] = container
        return container

    def compose_image(self) -> str:
        text = self.compose_file.read_text(encoding="utf-8")
        match = _IMAGE_LINE.search(text)
        if match is None:
            raise AssertionError(f"{self.compose_file} has no image line")
        return match.group(1)

    def _dispatch(
        self, argv: list[str], kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        handler = {
            "compose": self._compose,
            "volume": self._volume,
            "ps": self._ps,
            "inspect": self._inspect,
            "image": self._image,
            "pull": self._pull,
            "run": self._run,
            "stop": self._stop,
            "start": self._start,
        }.get(argv[1] if len(argv) > 1 else "")
        if handler is None:
            raise AssertionError(f"unexpected docker command: {argv}")
        return handler(argv, kwargs)

    def _compose(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        if "config" in argv:
            return self._compose_config(argv)
        if "up" in argv:
            return self._compose_up(argv)
        if argv[-6:] == ["ps", "-a", "--status", "created", "-q", _SERVICE]:
            found = self._service_container()
            created = found is not None and not found.running and found.started_at == _ZERO_TIME
            return _completed(argv, 0, stdout=f"{found.id}\n" if found and created else "")
        raise AssertionError(f"unexpected compose command: {argv}")

    def _compose_config(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        config: dict[str, object] = {
            "name": _PROJECT,
            "services": {
                _SERVICE: {
                    "image": self.compose_image(),
                    "container_name": _CONTAINER_NAME,
                    "volumes": self._service_volumes(),
                }
            },
            "volumes": {"neo4j_data": {"name": _VOLUME}},
        }
        return _completed(argv, 0, stdout=json.dumps(config))

    def _service_volumes(self) -> list[dict[str, object]]:
        """The neo4j service `volumes` list: `compose_mounts` when set, else the named volume."""
        if self.compose_mounts is not None:
            return self.compose_mounts
        return [{"type": "volume", "source": "neo4j_data", "target": "/data"}]

    def _compose_up(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.up_calls.append(list(argv))
        self.up_images.append(self.compose_image())
        if self.up_fails:
            if self.up_fails_with_created_container:
                self._leave_failed_container()
            return _completed(argv, 1, stderr="compose up failed")
        self._set_service_running()
        return _completed(argv, 0)

    def _leave_failed_container(self) -> None:
        """A compose up that failed after creating the container: never started, exit code 128."""
        for container in self.containers.values():
            if container.name == _CONTAINER_NAME:
                container.name = _OLD_CONTAINER_NAME
        self.add_container(
            cid="failed-new",
            name=_CONTAINER_NAME,
            running=False,
            exit_code=128,
            started_at=_ZERO_TIME,
            tarball=_NEW_TARBALL,
        )

    def _set_service_running(self) -> None:
        container = self._service_container()
        if container is None:
            container = self.add_container(
                cid=self._new_container_id(),
                running=False,
                exit_code=0,
                started_at=_ZERO_TIME,
                tarball=None,
            )
        container.tarball = _NEW_TARBALL
        self._mark_started(container)

    def _service_container(self) -> FakeContainer | None:
        for container in self.containers.values():
            if container.name == _CONTAINER_NAME:
                return container
            if container.project == _PROJECT and container.service == _SERVICE:
                return container
        return None

    def _new_container_id(self) -> str:
        candidate = "neo4j-service"
        suffix = 1
        while candidate in self.containers:
            suffix += 1
            candidate = f"neo4j-service-{suffix}"
        return candidate

    def _mark_started(self, container: FakeContainer) -> None:
        self.start_serial += 1
        container.running = True
        container.exit_code = 0
        moment = _START_BASE + timedelta(seconds=self.start_serial)
        container.started_at = moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _volume(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        if argv[2:3] != ["ls"]:
            raise AssertionError(f"unexpected volume command: {argv}")
        names = "".join(f"{name}\n" for name in self.volumes)
        return _completed(argv, 0, stdout=names)

    def _ps(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        ids = "".join(f"{cid}\n" for cid in self.containers)
        return _completed(argv, 0, stdout=ids)

    def _inspect(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        entries = [self._inspect_entry(self.containers[cid]) for cid in argv[2:]]
        return _completed(argv, 0, stdout=json.dumps(entries))

    @staticmethod
    def _inspect_entry(container: FakeContainer) -> dict[str, object]:
        env = [f"NEO4J_TARBALL={container.tarball}"] if container.tarball else []
        mounts = [
            {
                "Type": mount.kind,
                "Name": mount.name,
                "Destination": mount.destination,
                "Source": mount.source,
            }
            for mount in container.mounts
        ]
        return {
            "Id": container.id,
            "Name": "/" + container.name,
            "State": {
                "Running": container.running,
                "ExitCode": container.exit_code,
                "StartedAt": container.started_at,
            },
            "Config": {
                "Env": env,
                "Labels": {
                    _PROJECT_LABEL: container.project,
                    _SERVICE_LABEL: container.service,
                },
            },
            "Mounts": mounts,
        }

    def _image(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        image = argv[-1]
        if image in self.local_images:
            return _completed(argv, 0, stdout="[]")
        return _completed(
            argv, 1, stderr=f"Error response from daemon: No such image: {image}"
        )

    def _pull(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        image = argv[-1]
        if self.pull_fails:
            return _completed(
                argv, 1, stderr="Error response from daemon: pull access denied"
            )
        self.local_images.add(image)
        return _completed(argv, 0, stdout=f"Pulled {image}\n")

    def _run(
        self, argv: list[str], kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        entrypoint = _flag_value(argv, "--entrypoint")
        source = _mount_source(_flag_value(argv, "-v"))
        if entrypoint == "sh":
            return self._sh_probe(argv, source)
        if entrypoint == "du":
            self._volume_has_data(source)
            return _completed(argv, 0, stdout="1024\t/data\n")
        if entrypoint == "tar":
            return self._tar(argv, kwargs, source)
        raise AssertionError(f"unexpected entrypoint {entrypoint!r} in {argv}")

    def _volume_has_data(self, source: str) -> bool:
        if source not in self.volumes:
            raise AssertionError(
                f"docker run used missing volume {source!r}; it must not be created"
            )
        return self.volumes[source]

    def _sh_probe(
        self, argv: list[str], source: str
    ) -> subprocess.CompletedProcess[str]:
        """The /data probe: an overridden result when set, else a DATA or NODATA marker."""
        if self.probe_result is not None:
            returncode, stdout = self.probe_result
            return _completed(argv, returncode, stdout=stdout)
        marker = "DATA\n" if self._volume_has_data(source) else "NODATA\n"
        return _completed(argv, 0, stdout=marker)

    def _tar(
        self, argv: list[str], kwargs: dict[str, object], source: str
    ) -> subprocess.CompletedProcess[str]:
        self._volume_has_data(source)
        if self.raise_interrupt:
            raise KeyboardInterrupt
        if self.write_error:
            raise OSError("disk full")
        if self.tar_exit:
            return _completed(argv, self.tar_exit, stderr="tar: simulated failure")
        data = _tar_gz()
        if self.truncate_gz:
            data = data[: max(1, len(data) // 2)]
        stdout = kwargs.get("stdout")
        if not isinstance(stdout, io.BufferedIOBase):
            raise AssertionError("tar must write to a binary file object passed as stdout")
        stdout.write(data)
        if self.on_tar is not None:
            self.on_tar()
        return _completed(argv, 0)

    def _stop(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        container = self.containers[argv[-1]]
        if self.stop_interrupts and not container.stopping:
            # Ctrl-C during `docker stop`: the container is still up and shutting down.
            container.stopping = True
            raise KeyboardInterrupt
        container.stopping = False
        container.running = False
        container.exit_code = self.stop_exit_code
        return _completed(argv, 0)

    def _start(
        self, argv: list[str], _kwargs: dict[str, object]
    ) -> subprocess.CompletedProcess[str]:
        if self.interrupt_on_start:
            raise KeyboardInterrupt
        container = self.containers[argv[-1]]
        if self.start_noop or container.stopping:
            return _completed(argv, 0)
        self._mark_started(container)
        return _completed(argv, 0)


def _write_state(state_dir: Path) -> None:
    state_dir.mkdir(parents=True)
    (state_dir / ".env").write_text(
        "NEO4J_URI=bolt://localhost:7687\nNEO4J_PASSWORD=secret\n", encoding="utf-8"
    )
    (state_dir / "notes.txt").write_text("remember this\n", encoding="utf-8")
    (state_dir / "keys").mkdir()
    (state_dir / "keys" / "key.txt").write_text("secret-key\n", encoding="utf-8")
    if os.name != "nt":
        (state_dir / "notes-link.txt").symlink_to("notes.txt")


def _compose_text(image: str, newline: str = "\n") -> str:
    body = [line.format(image=image) for line in _COMPOSE_LINES]
    return newline.join(body) + newline


def _make_env(
    fake: FakeDocker,
    state_dir: Path,
    *,
    questions: list[str],
    lines: list[str],
    answer: bool,
    is_tty: bool,
    port_busy: bool,
) -> UpgradeEnv:
    def _confirm(question: str) -> bool:
        questions.append(question)
        return answer

    def _say(line: str) -> None:
        lines.append(line)

    def _start() -> str:
        return compose_neo4j_up(state_dir, run=fake)

    return UpgradeEnv(
        state_dir=state_dir,
        env_file=state_dir / ".env",
        menhir_host="127.0.0.1",
        menhir_port=8123,
        run=fake.run,
        confirm=_confirm,
        is_tty=lambda: is_tty,
        port_in_use=lambda _host, _port: port_busy,
        start=_start,
        say=_say,
        now=lambda: _FIXED_NOW,
        disk_usage=lambda _path: _Disk(free=10**12),
        sleep=lambda _seconds: None,
    )


@dataclass
class World:
    fake: FakeDocker
    state_dir: Path
    compose_file: Path
    backup_folder: Path
    env: UpgradeEnv
    questions: list[str]
    lines: list[str]


def _world(
    tmp_path: Path,
    *,
    image: str = _OLD_IMAGE,
    newline: str = "\n",
    answer: bool = True,
    is_tty: bool = True,
    port_busy: bool = False,
) -> World:
    home = tmp_path / "home"
    state_dir = home / ".menhir"
    _write_state(state_dir)
    compose_file = state_dir / "docker-compose.yml"
    compose_file.write_bytes(_compose_text(image, newline).encode("utf-8"))
    fake = FakeDocker(compose_file)
    questions: list[str] = []
    lines: list[str] = []
    env = _make_env(
        fake,
        state_dir,
        questions=questions,
        lines=lines,
        answer=answer,
        is_tty=is_tty,
        port_busy=port_busy,
    )
    return World(
        fake=fake,
        state_dir=state_dir,
        compose_file=compose_file,
        backup_folder=home / _BACKUP_NAME,
        env=env,
        questions=questions,
        lines=lines,
    )


def _old_stack(fake: FakeDocker) -> FakeContainer:
    fake.volumes[_VOLUME] = True
    return fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=True,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
    )


def _call_kind(argv: list[str]) -> str:
    if argv[:2] == ["docker", "compose"] and "up" in argv:
        return "up"
    if argv[:2] == ["docker", "stop"]:
        return "stop"
    if argv[:2] == ["docker", "start"]:
        return "start"
    if argv[:2] == ["docker", "run"] and "--entrypoint" in argv:
        return "run-" + argv[argv.index("--entrypoint") + 1]
    return "other"


def _has_call(fake: FakeDocker, kind: str) -> bool:
    return any(_call_kind(argv) == kind for argv in fake.calls)


def _call_index(fake: FakeDocker, kind: str) -> int:
    for index, argv in enumerate(fake.calls):
        if _call_kind(argv) == kind:
            return index
    raise AssertionError(f"no {kind} call among {fake.calls}")


def _ran_any_container(fake: FakeDocker) -> bool:
    return any(argv[:2] == ["docker", "run"] for argv in fake.calls)


def _started_ids(fake: FakeDocker) -> list[str]:
    return [argv[-1] for argv in fake.calls if argv[:2] == ["docker", "start"]]


def _assert_refused_without_changes(world: World, original: bytes) -> None:
    assert world.compose_file.read_bytes() == original
    assert not world.backup_folder.exists()
    assert not _has_call(world.fake, "stop")
    assert not _has_call(world.fake, "run-tar")
    assert not _has_call(world.fake, "up")
    assert world.fake.up_calls == []
    assert world.fake.containers[_OLD_CONTAINER_ID].running is True


def _arm_backup_failure(fake: FakeDocker, failure: str) -> None:
    if failure == "tar-exit":
        fake.tar_exit = 1
    elif failure == "truncated-gzip":
        fake.truncate_gz = True
    elif failure == "write-error":
        fake.write_error = True
    elif failure == "interrupt":
        fake.raise_interrupt = True
    elif failure != "state-copy-error":
        raise AssertionError(f"unknown failure {failure}")


def _copy_state_fails(_state_dir: Path, _folder: Path) -> None:
    raise UpError("cannot copy state: simulated failure")


# --- 1. package install


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_package_install_stops_backs_up_edits_image_and_starts(
    tmp_path: Path, newline: str
) -> None:
    world = _world(tmp_path, newline=newline)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)

    result = guided_start(world.compose_file, world.env)

    assert result.upgraded is True
    assert result.backup == tmp_path / "home" / _BACKUP_NAME
    assert result.description == f"docker compose up -d neo4j ({world.compose_file})"
    assert _call_index(world.fake, "stop") < _call_index(world.fake, "run-tar")
    assert _call_index(world.fake, "run-tar") < _call_index(world.fake, "up")
    assert world.fake.up_images == [NEW_NEO4J_IMAGE]
    assert world.compose_file.read_bytes() == original.replace(
        _OLD_IMAGE.encode(), NEW_NEO4J_IMAGE.encode()
    )
    if newline == "\r\n":
        data = world.compose_file.read_bytes()
        assert b"\r\n" in data
        assert b"\n" not in data.replace(b"\r\n", b"")
    folder = result.backup
    assert folder is not None
    assert (folder / "neo4j-data.tar.gz").is_file()
    assert not (folder / "neo4j-data.tar.gz.partial").exists()
    assert list(folder.glob("*.partial")) == []
    assert (folder / "docker-compose.yml").read_bytes() == original
    state = folder / "state"
    assert (state / "notes.txt").read_text(encoding="utf-8") == "remember this\n"
    assert (state / ".env").is_file()
    assert (state / "keys" / "key.txt").is_file()
    if os.name != "nt":
        assert (state / "notes-link.txt").is_symlink()
    with tarfile.open(folder / "neo4j-data.tar.gz", "r:gz") as archive:
        assert "databases/neo4j/x" in archive.getnames()
    assert container.running is True
    assert container.tarball == _NEW_TARBALL


# --- 2. checkout with new compose


def test_checkout_with_new_compose_asks_backs_up_and_keeps_compose(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True
    assert result.backup == world.backup_folder
    assert (world.backup_folder / "neo4j-data.tar.gz").is_file()
    assert world.compose_file.read_bytes() == original
    assert world.fake.up_calls and world.fake.up_images == [NEW_NEO4J_IMAGE]
    assert container.running is True
    assert container.tarball == _NEW_TARBALL


# --- 3. no container but volume has data


def test_missing_container_but_volume_with_data_still_asks(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert any("could not tell which Neo4j version" in line for line in world.lines)
    assert result.upgraded is True
    assert result.backup == world.backup_folder
    assert (world.backup_folder / "neo4j-data.tar.gz").is_file()
    assert world.fake.up_images == [NEW_NEO4J_IMAGE]


# --- 4. created but never started 2026.11 container


def test_created_but_never_started_2026_11_container_still_asks(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="created",
        name=_CONTAINER_NAME,
        running=False,
        exit_code=0,
        started_at=_ZERO_TIME,
        tarball=_NEW_TARBALL,
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert any("could not tell which Neo4j version" in line for line in world.lines)
    found = [line for line in world.lines if line.startswith("found existing")]
    assert found and "2026.11" not in found[0]
    assert result.upgraded is True
    assert result.backup == world.backup_folder


# --- 5. proven new / fresh install


def test_started_2026_11_container_starts_without_question_or_backup(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    container = world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=True,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_NEW_TARBALL,
    )

    result = guided_start(world.compose_file, world.env)

    assert world.questions == []
    assert result.upgraded is False
    assert result.backup is None
    assert not world.backup_folder.exists()
    assert not _has_call(world.fake, "stop")
    assert len(world.fake.up_calls) == 1
    assert container.running is True


@pytest.mark.parametrize(
    ("image", "starts"),
    [("registry.example/neo4j:2026.11.0", True), ("neo4j:latest", True), (_OLD_IMAGE, False)],
)
def test_converted_data_refuses_only_an_image_known_to_be_old(
    tmp_path: Path, image: str, starts: bool
) -> None:
    world = _world(tmp_path, image=image)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=True,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_NEW_TARBALL,
    )

    if starts:
        assert guided_start(world.compose_file, world.env).upgraded is False
    else:
        with pytest.raises(UpError, match="already opened"):
            guided_start(world.compose_file, world.env)

    assert world.questions == []
    assert len(world.fake.up_calls) == int(starts)


def test_fresh_install_probes_nothing_and_creates_no_volume(tmp_path: Path) -> None:
    world = _world(tmp_path)

    result = guided_start(world.compose_file, world.env)

    assert world.questions == []
    assert not _ran_any_container(world.fake)
    assert world.fake.volumes == {}
    assert result.upgraded is False
    assert result.backup is None
    assert len(world.fake.up_calls) == 1
    assert world.fake.up_images == [NEW_NEO4J_IMAGE]
    assert world.compose_file.read_bytes() == _compose_text(NEW_NEO4J_IMAGE).encode()


# --- 6. refusals before any change


def test_answer_no_stops_without_changes(tmp_path: Path) -> None:
    world = _world(tmp_path, answer=False)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="cancelled"):
        guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    _assert_refused_without_changes(world, original)


def test_no_terminal_refuses_before_asking_and_changes_nothing(tmp_path: Path) -> None:
    world = _world(tmp_path, is_tty=False)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="interactive terminal"):
        guided_start(world.compose_file, world.env)

    assert world.questions == []
    _assert_refused_without_changes(world, original)


def test_port_in_use_refuses_before_asking_and_changes_nothing(tmp_path: Path) -> None:
    world = _world(tmp_path, port_busy=True)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="still answering"):
        guided_start(world.compose_file, world.env)

    assert world.questions == []
    _assert_refused_without_changes(world, original)


# --- 7. backup failures


@pytest.mark.parametrize(
    "failure",
    ["tar-exit", "truncated-gzip", "write-error", "state-copy-error", "interrupt"],
)
def test_backup_failure_leaves_compose_and_restarts_old_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    _arm_backup_failure(world.fake, failure)
    if failure == "state-copy-error":
        monkeypatch.setattr(neo4j_upgrade, "copy_state_dir", _copy_state_fails)

    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            guided_start(world.compose_file, world.env)
        assert any(
            "partial backup" in line and str(world.backup_folder) in line
            for line in world.lines
        )
    else:
        with pytest.raises(UpError) as caught:
            guided_start(world.compose_file, world.env)
        assert str(world.backup_folder) in str(caught.value)

    assert world.compose_file.read_bytes() == original
    assert not _has_call(world.fake, "up")
    assert world.fake.up_calls == []
    assert container.running is True
    assert container.id in _started_ids(world.fake)
    assert world.backup_folder.exists()


# --- 8. container restarted during the backup


def test_container_restarted_during_backup_stops_without_edit_or_up(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)

    def _restart() -> None:
        container.running = True
        container.started_at = "2026-12-29T12:30:00Z"

    world.fake.on_tar = _restart

    with pytest.raises(UpError, match="started again"):
        guided_start(world.compose_file, world.env)

    assert world.compose_file.read_bytes() == original
    assert not _has_call(world.fake, "up")
    assert world.fake.up_calls == []
    assert container.running is True
    assert container.started_at != _RUNNING_STARTED
    assert world.backup_folder.exists()


# --- 9. facts change between the question and the yes


def _confirm_then(questions: list[str], change: Callable[[], None]) -> Callable[[str], bool]:
    """A yes that first changes the world, as a watchdog or a second terminal would."""

    def _confirm(question: str) -> bool:
        questions.append(question)
        change()
        return True

    return _confirm


def test_second_container_after_the_yes_stops_before_any_stop(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    def _add_container() -> None:
        world.fake.add_container(cid="other", name="other-neo4j", project="other")

    env = replace(world.env, confirm=_confirm_then(world.questions, _add_container))

    with pytest.raises(UpError, match="situation changed"):
        guided_start(world.compose_file, env)

    assert len(world.questions) == 1
    _assert_refused_without_changes(world, original)


def test_compose_image_change_after_the_yes_stops_before_any_stop(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)
    edited = _compose_text(NEW_NEO4J_IMAGE).encode("utf-8")

    def _change_image() -> None:
        world.compose_file.write_bytes(edited)

    env = replace(world.env, confirm=_confirm_then(world.questions, _change_image))

    with pytest.raises(UpError, match="situation changed"):
        guided_start(world.compose_file, env)

    assert len(world.questions) == 1
    _assert_refused_without_changes(world, edited)


# --- 10. unclean exit code 137


def test_unclean_exit_code_before_the_stop_refuses_before_asking(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=False,
        exit_code=137,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
    )

    with pytest.raises(UpError, match="code 137") as caught:
        guided_start(world.compose_file, world.env)

    assert f"docker start {_CONTAINER_NAME}" in str(caught.value)
    assert world.questions == []
    assert world.compose_file.read_bytes() == original
    assert not world.backup_folder.exists()
    assert not _has_call(world.fake, "stop")
    assert not _has_call(world.fake, "run-tar")
    assert not _has_call(world.fake, "up")
    assert world.fake.up_calls == []


def test_unclean_exit_code_after_the_stop_restarts_old_and_keeps_no_backup(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    world.fake.stop_exit_code = 137

    with pytest.raises(UpError, match="code 137") as caught:
        guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert "started again" in str(caught.value)
    assert world.compose_file.read_bytes() == original
    assert not world.backup_folder.exists()
    assert _has_call(world.fake, "stop")
    assert not _has_call(world.fake, "run-tar")
    assert not _has_call(world.fake, "up")
    assert world.fake.up_calls == []
    assert container.running is True
    assert _started_ids(world.fake) == [container.id]


# --- 11. compose up fails after the edit


def test_compose_up_failure_after_the_edit_names_the_backup_and_restarts_nothing(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)
    world.fake.up_fails = True

    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, world.env)

    message = str(caught.value)
    assert str(world.backup_folder) in message
    assert "Going back to the old version" in message
    assert container.running is False
    assert _started_ids(world.fake) == []
    assert world.compose_file.read_bytes() == _compose_text(NEW_NEO4J_IMAGE).encode("utf-8")
    assert (world.backup_folder / "neo4j-data.tar.gz").is_file()


def test_second_run_after_a_failed_up_asks_again_and_backs_up_into_a_new_folder(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)
    world.fake.up_fails = True
    with pytest.raises(UpError):
        guided_start(world.compose_file, world.env)
    later = datetime(2026, 12, 29, 13, 0, 0, tzinfo=timezone.utc)
    second_folder = world.backup_folder.parent / "menhir-backup-20261229T130000Z"
    world.fake.up_fails = False

    result = guided_start(world.compose_file, replace(world.env, now=lambda: later))

    assert len(world.questions) == 2
    assert result.upgraded is True
    assert result.backup == second_folder
    assert second_folder != world.backup_folder
    assert (world.backup_folder / "neo4j-data.tar.gz").is_file()
    assert (second_folder / "neo4j-data.tar.gz").is_file()
    assert len(world.fake.up_calls) == 2
    assert world.fake.up_images == [NEW_NEO4J_IMAGE, NEW_NEO4J_IMAGE]
    assert container.running is True
    assert container.tarball == _NEW_TARBALL


# --- 12. too little free space


def test_too_little_free_space_refuses_before_the_question(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    env = replace(world.env, disk_usage=lambda _path: _Disk(free=512 * 1024))

    with pytest.raises(UpError, match="not enough free disk space") as caught:
        guided_start(world.compose_file, env)

    assert "free 0.5 MB" in str(caught.value)
    assert world.questions == []
    assert world.lines == []
    _assert_refused_without_changes(world, original)


# --- 13. an image the edit cannot change safely


def test_enterprise_image_refuses_before_anything_is_stopped(tmp_path: Path) -> None:
    world = _world(tmp_path, image="neo4j:5-enterprise")
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="not a plain Neo4j 5 Community image") as caught:
        guided_start(world.compose_file, world.env)

    assert "line 3" in str(caught.value)
    assert "Moving from Neo4j 5" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)


def test_variable_image_refuses_before_anything_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`docker compose config` resolves ${NEO4J_IMAGE} from the shell: the config image is old
    while the line holding it is only a variable, so the edit must not touch it."""
    world = _world(tmp_path, image="${NEO4J_IMAGE}")
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    monkeypatch.setattr(FakeDocker, "compose_image", lambda _self: _OLD_IMAGE)

    with pytest.raises(UpError, match="lines found: none") as caught:
        guided_start(world.compose_file, world.env)

    assert "Moving from Neo4j 5" in str(caught.value)
    assert "${NEO4J_IMAGE}" in world.compose_file.read_text(encoding="utf-8")
    assert world.questions == []
    _assert_refused_without_changes(world, original)


_TWO_IMAGE_LINES = (
    "services:",
    "  neo4j:",
    "    image: {image}",
    "    container_name: menhir-neo4j",
    "    volumes:",
    "      - neo4j_data:/data",
    "  admin:",
    "    image: neo4j:5",
    "",
    "volumes:",
    "  neo4j_data:",
)


def test_plain_line_of_another_service_is_not_edited(tmp_path: Path) -> None:
    """The neo4j service uses a long reference; only `admin` has the plain `neo4j:5-community` line."""
    world = _world(tmp_path, image="docker.io/library/neo4j:5-community")
    world.compose_file.write_text(
        "\n".join(
            line.format(image="docker.io/library/neo4j:5-community")
            for line in _TWO_IMAGE_LINES
        ).replace("image: neo4j:5\n", "image: neo4j:5-community\n")
        + "\n",
        encoding="utf-8",
    )
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="not the image of service neo4j") as caught:
        guided_start(world.compose_file, world.env)

    assert "Moving from Neo4j 5" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)


def test_two_image_lines_refuse_before_anything_is_stopped(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.compose_file.write_text(
        "\n".join(line.format(image=_OLD_IMAGE) for line in _TWO_IMAGE_LINES) + "\n",
        encoding="utf-8",
    )
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    with pytest.raises(UpError, match="lines found: 3, 8") as caught:
        guided_start(world.compose_file, world.env)

    assert "Moving from Neo4j 5" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)


# --- 14. another running container on the same data


def test_foreign_running_container_on_the_same_volume_refuses_and_names_it(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    world.fake.add_container(cid="foreign", name="foreign-neo4j", project="other")

    with pytest.raises(UpError, match="foreign-neo4j") as caught:
        guided_start(world.compose_file, world.env)

    assert "stop it (docker stop)" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)


# --- 15. docker errors instead of answers


def _failing_run(fake: FakeDocker, prefix: list[str]) -> Run:
    """A docker that fails every command starting with *prefix*, as a dead daemon does."""

    def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[: len(prefix)] == prefix:
            return _completed(argv, 1, stderr="Error response from daemon: not reachable")
        return fake.run(argv, **kwargs)

    return _run


def test_volume_ls_error_stops_instead_of_counting_as_no_data(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    env = replace(world.env, run=_failing_run(world.fake, ["docker", "volume", "ls"]))

    with pytest.raises(UpError, match="docker volume failed") as caught:
        guided_start(world.compose_file, env)

    assert "not reachable" in str(caught.value)
    assert world.questions == []
    assert not _ran_any_container(world.fake)
    _assert_refused_without_changes(world, original)


def test_inspect_error_stops_instead_of_ignoring_the_containers(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    env = replace(world.env, run=_failing_run(world.fake, ["docker", "inspect"]))

    with pytest.raises(UpError, match="docker inspect failed") as caught:
        guided_start(world.compose_file, env)

    assert "not reachable" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)


# --- 16. --check reads only


def _verbs_called(fake: FakeDocker) -> set[str]:
    return {argv[1] for argv in fake.calls}


def _assert_check_report_only_reads(fake: FakeDocker) -> None:
    assert _verbs_called(fake) <= {"compose", "volume", "ps", "inspect"}
    for argv in fake.calls:
        if argv[1] == "compose":
            assert "config" in argv and "up" not in argv
        if argv[1] == "volume":
            assert argv[2:3] == ["ls"]
    assert not _has_call(fake, "stop")
    assert not _has_call(fake, "up")
    assert not _ran_any_container(fake)
    assert fake.up_calls == []


def test_check_report_names_old_data_without_changing_anything(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)

    sentence = check_report(world.compose_file, world.fake.run)

    assert sentence is not None
    assert f"volume {_VOLUME}" in sentence
    assert "Neo4j 5.26" in sentence
    assert "would ask and back it up first" in sentence
    assert sentence.endswith(".")
    assert _verbs_called(world.fake) == {"compose", "volume", "ps", "inspect"}
    _assert_check_report_only_reads(world.fake)
    assert world.fake.volumes == {_VOLUME: True}
    assert world.questions == []
    assert world.compose_file.read_bytes() == _compose_text(_OLD_IMAGE).encode("utf-8")


def test_check_report_is_silent_for_data_already_on_2026_11(tmp_path: Path) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=True,
        started_at="2026-12-29T10:00:00Z",
        tarball=_NEW_TARBALL,
    )

    assert check_report(world.compose_file, world.fake.run) is None
    _assert_check_report_only_reads(world.fake)


def test_check_report_is_silent_for_a_fresh_install(tmp_path: Path) -> None:
    world = _world(tmp_path)

    assert check_report(world.compose_file, world.fake.run) is None
    _assert_check_report_only_reads(world.fake)
    assert world.fake.volumes == {}


# --- unit: image classification and the image the bundled compose ships


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("neo4j:5", "old"),
        ("neo4j:5-community", "old"),
        ("docker.io/library/neo4j:5.26", "old"),
        ("neo4j:2026.11.0-community", "ok"),
        ("neo4j:latest", "unknown"),
        ("${X}", "unknown"),
        ("neo4j:2026", "unknown"),
        ("neo4j:2026-community", "unknown"),
        ("neo4j:2027", "unknown"),
        ("neo4j:4-community", "old"),
        ("neo4j:2026.10.0", "old"),
    ],
    ids=[
        "bare-5", "community-5", "docker-io-library", "new-2026-11", "latest", "variable",
        "bare-2026", "bare-2026-community", "bare-2027", "bare-4", "2026-10",
    ],
)
def test_classify_image_table(image: str, expected: ImageClass) -> None:
    assert classify_image(image) == expected


def test_new_neo4j_image_is_the_image_of_the_bundled_compose(tmp_path: Path) -> None:
    """The upgrade names the image the bundled compose ships; the two cannot drift apart."""
    compose_file = tmp_path / "docker-compose.yml"
    compose_neo4j_up(tmp_path, run=lambda argv, **_kwargs: _completed(argv, 0))
    match = _IMAGE_LINE.search(compose_file.read_text(encoding="utf-8"))
    assert match is not None
    assert match.group(1) == NEW_NEO4J_IMAGE


# --- unit: the start time of a container


def test_parse_started_ignores_the_zero_time_and_empty_values() -> None:
    assert neo4j_upgrade._parse_started(_ZERO_TIME) is None
    assert neo4j_upgrade._parse_started("") is None


def test_parse_started_reads_nanoseconds_as_microseconds() -> None:
    parsed = neo4j_upgrade._parse_started("2026-12-29T11:00:00.123456789Z")

    assert parsed is not None
    assert parsed == datetime(
        2026, 12, 29, 11, 0, 0, 123456, tzinfo=timezone.utc
    )


def test_parse_started_refuses_garbage() -> None:
    with pytest.raises(UpError):
        neo4j_upgrade._parse_started("yesterday")


# --- 15. the last opener decides


def test_failed_up_with_a_created_container_asks_again_on_the_next_run(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)
    world.fake.up_fails = True
    world.fake.up_fails_with_created_container = True

    with pytest.raises(UpError, match="compose up failed") as caught:
        guided_start(world.compose_file, world.env)

    later = datetime(2026, 12, 29, 13, 0, 0, tzinfo=timezone.utc)
    world.fake.up_fails = False
    result = guided_start(world.compose_file, replace(world.env, now=lambda: later))

    assert len(world.questions) == 2
    assert result.upgraded is True
    assert container.running is True
    assert "docker start" not in str(caught.value)
    assert not any("docker start" in line for line in world.lines)


def test_user_failed_up_with_a_created_container_asks_once_and_starts(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="failed-new",
        name=_CONTAINER_NAME,
        running=False,
        exit_code=128,
        started_at=_ZERO_TIME,
        tarball=_NEW_TARBALL,
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True
    assert not _has_call(world.fake, "start")
    assert "--force-recreate" in world.fake.up_calls[-1]


def test_neo4j_5_that_ran_later_than_a_2026_11_container_still_asks(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=False,
        exit_code=0,
        started_at="2026-12-29T09:00:00Z",
        tarball=_NEW_TARBALL,
    )
    world.fake.add_container(
        cid="old",
        name=_NEO4J_5_NAME,
        running=False,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_OLD_TARBALL,
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True


def test_running_neo4j_5_is_the_last_opener_though_a_2026_11_one_ran_earlier(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=False,
        exit_code=0,
        started_at="2026-12-29T09:00:00Z",
        tarball=_NEW_TARBALL,
    )
    world.fake.add_container(
        cid="old",
        name=_NEO4J_5_NAME,
        running=True,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_OLD_TARBALL,
    )

    target = neo4j_upgrade.read_target(world.compose_file, world.fake.run)
    containers = neo4j_upgrade.find_containers(target, world.fake.run)

    assert [container.id for container in neo4j_upgrade.last_openers(containers)] == [
        "old"
    ]
    assert neo4j_upgrade.is_proven_new(containers) is False


def test_neo4j_5_that_ran_earlier_than_a_2026_11_container_starts_without_question(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=NEW_NEO4J_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="old",
        name=_NEO4J_5_NAME,
        running=False,
        exit_code=0,
        started_at="2026-12-29T09:00:00Z",
        tarball=_OLD_TARBALL,
    )
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=False,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_NEW_TARBALL,
    )

    result = guided_start(world.compose_file, world.env)

    assert world.questions == []
    assert result.upgraded is False
    assert result.backup is None
    assert not world.backup_folder.exists()


# --- 18. a container counts for this data only when its mount says so


def _bind_target(world: World, source: str) -> None:
    """The compose service binds a host directory at /data and the fake finds data there."""
    world.fake.compose_mounts = [{"type": "bind", "source": source, "target": "/data"}]
    world.fake.volumes[source] = True
    world.fake.volumes[_mount_source(source)] = True


def _bind_mount(source: str) -> FakeMount:
    """A container mount that binds a host path at /data."""
    return FakeMount(kind="bind", name="", destination="/data", source=source)


def test_normalise_path_maps_docker_desktop_spellings() -> None:
    normalise = neo4j_upgrade._normalise_path

    assert normalise("/host_mnt/c/x") == normalise("c:/x")
    assert normalise("/run/desktop/mnt/host/c/x") == normalise("c:/x")
    assert normalise("/host_mnt/Users/x") == normalise("/Users/x")


def test_normalise_path_ignores_trailing_slash_and_keeps_other_paths_apart() -> None:
    normalise = neo4j_upgrade._normalise_path

    assert normalise("/Users/x/") == normalise("/Users/x")
    assert normalise("/Users/x") != normalise("/Users/y")


def test_bind_target_with_running_own_container_on_other_source_names_the_stop(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    source = str(tmp_path / "data")
    other = str(tmp_path / "other")
    _bind_target(world, source)
    original = world.compose_file.read_bytes()
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=True,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
        mounts=[_bind_mount(other)],
    )

    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, world.env)

    message = str(caught.value)
    assert f"docker stop {_CONTAINER_NAME}" in message
    assert other in message
    assert source in message
    assert world.questions == []
    _assert_refused_without_changes(world, original)


def test_bind_target_matches_a_container_source_on_the_docker_desktop_spelling(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    _bind_target(world, "/Users/x/menhir")
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=True,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
        mounts=[_bind_mount("/host_mnt/Users/x/menhir")],
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_bind_target_matches_a_container_source_through_a_symlink(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    world = _world(tmp_path)
    _bind_target(world, str(link))
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=True,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
        mounts=[_bind_mount(str(real))],
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True


def test_running_container_with_the_volume_elsewhere_refuses_and_stopped_is_ignored(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    elsewhere = world.fake.add_container(
        cid="elsewhere",
        name="other-neo4j",
        project="other",
        mounts=[FakeMount(destination="/other")],
    )

    with pytest.raises(UpError, match="other-neo4j") as caught:
        guided_start(world.compose_file, world.env)

    assert "stop it (docker stop)" in str(caught.value)
    assert world.questions == []
    _assert_refused_without_changes(world, original)

    elsewhere.running = False
    target = neo4j_upgrade.read_target(world.compose_file, world.fake.run)
    found = neo4j_upgrade.find_containers(target, world.fake.run)

    assert "elsewhere" not in [container.id for container in found]
    result = guided_start(world.compose_file, world.env)
    assert len(world.questions) == 1
    assert result.upgraded is True


def test_stopped_own_container_on_other_data_is_ignored(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID,
        name=_CONTAINER_NAME,
        running=False,
        started_at=_RUNNING_STARTED,
        tarball=_OLD_TARBALL,
        mounts=[FakeMount(name="other_data")],
    )

    result = guided_start(world.compose_file, world.env)

    assert len(world.questions) == 1
    assert result.upgraded is True


# --- 19. the /data probe must print a known marker


def test_probe_exit_1_with_empty_output_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    world.fake.probe_result = (1, "")

    with pytest.raises(UpError, match="looking for a database"):
        guided_start(world.compose_file, world.env)

    assert world.questions == []


def test_probe_unknown_output_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    world.fake.probe_result = (0, "oops\n")

    with pytest.raises(UpError, match="looking for a database") as caught:
        guided_start(world.compose_file, world.env)

    assert "oops" in str(caught.value)
    assert world.questions == []


def test_probe_nodata_on_an_old_image_edits_the_image_and_starts(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    world.fake.probe_result = (0, "NODATA\n")

    result = guided_start(world.compose_file, world.env)

    assert world.questions == []
    assert result.upgraded is False
    assert result.backup is None
    assert world.fake.up_images == [NEW_NEO4J_IMAGE]
    assert world.compose_file.read_bytes() == _compose_text(NEW_NEO4J_IMAGE).encode()


# --- 20. B8: compose mount shapes this command cannot read stop before any change


_B8_MOUNTS: dict[str, list[dict[str, object]]] = {
    "subpath": [
        {
            "type": "volume",
            "source": "neo4j_data",
            "target": "/data",
            "volume": {"subpath": "neo4j"},
        }
    ],
    "folder-inside-data": [
        {"type": "volume", "source": "neo4j_data", "target": "/data"},
        {"type": "volume", "source": "other", "target": "/data/databases"},
    ],
    "neo4j-data-link": [
        {"type": "volume", "source": "neo4j_data", "target": "/var/lib/neo4j/data"}
    ],
    "neo4j-data-link-below": [
        {
            "type": "volume",
            "source": "neo4j_data",
            "target": "/var/lib/neo4j/data/databases",
        }
    ],
}


def _assert_unreadable_mount_stops(world: World) -> str:
    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, world.env)
    message = str(caught.value)
    assert "cannot read safely" in message
    assert "Moving from Neo4j 5" in message
    assert world.questions == []
    assert not _has_call(world.fake, "stop")
    assert not _has_call(world.fake, "up")
    assert not _ran_any_container(world.fake)
    report = check_report(world.compose_file, world.fake.run)
    assert report is not None
    assert "would stop" in report
    assert not _has_call(world.fake, "stop")
    assert not _has_call(world.fake, "up")
    assert not _ran_any_container(world.fake)
    return message


@pytest.mark.parametrize("shape", list(_B8_MOUNTS))
def test_unreadable_mount_shapes_stop_without_touching_docker(
    tmp_path: Path, shape: str
) -> None:
    world = _world(tmp_path)
    world.fake.compose_mounts = _B8_MOUNTS[shape]
    world.fake.volumes[_VOLUME] = True

    message = _assert_unreadable_mount_stops(world)

    if shape == "subpath":
        assert "subpath" in message
        assert "/data" in message


# --- 21. --check reports the old image behind proven new data


def test_check_report_stops_for_proven_new_data_behind_an_old_image(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, image=_OLD_IMAGE)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid="new",
        name=_CONTAINER_NAME,
        running=True,
        exit_code=0,
        started_at="2026-12-29T10:00:00Z",
        tarball=_NEW_TARBALL,
    )

    sentence = check_report(world.compose_file, world.fake.run)

    assert sentence is not None
    assert "would stop" in sentence
    assert "already opened" in sentence
    _assert_check_report_only_reads(world.fake)


# --- the data archive check reads every header and every block (B4)

_MEMBER_COUNT = 12
_MEMBER_SPAN = 1024  # one header block plus one padded data block per member


def _raw_tar(names: list[str], *, fmt: int = tarfile.GNU_FORMAT, size: int = 100) -> bytes:
    """An uncompressed tar of small files; member k starts at k * _MEMBER_SPAN (short names)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=fmt) as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = size
            archive.addfile(info, io.BytesIO(b"x" * size))
    return buffer.getvalue()


def _databases_names(count: int = _MEMBER_COUNT) -> list[str]:
    return [f"databases/file{index}" for index in range(count)]


def _verify(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "neo4j-data.tar.gz.partial"
    path.write_bytes(payload)
    neo4j_upgrade.verify_data_tar(path)


def _assert_unreadable(tmp_path: Path, payload: bytes) -> None:
    with pytest.raises(UpError, match="the backup is not readable"):
        _verify(tmp_path, payload)


def test_strict_check_accepts_a_whole_archive(tmp_path: Path) -> None:
    _verify(tmp_path, gzip.compress(_raw_tar(_databases_names())))


def test_strict_check_refuses_a_damaged_middle_header(tmp_path: Path) -> None:
    raw = bytearray(_raw_tar(_databases_names()))
    raw[5 * _MEMBER_SPAN + 10] ^= 0xFF
    _assert_unreadable(tmp_path, gzip.compress(bytes(raw)))


def test_strict_check_refuses_a_wrong_gzip_crc(tmp_path: Path) -> None:
    packed = bytearray(gzip.compress(_raw_tar(_databases_names())))
    packed[-8] ^= 0xFF
    _assert_unreadable(tmp_path, bytes(packed))


def test_strict_check_refuses_a_wrong_gzip_length(tmp_path: Path) -> None:
    packed = bytearray(gzip.compress(_raw_tar(_databases_names())))
    packed[-1] ^= 0xFF
    _assert_unreadable(tmp_path, bytes(packed))


def test_strict_check_refuses_a_cut_inside_a_header(tmp_path: Path) -> None:
    raw = _raw_tar(_databases_names())
    _assert_unreadable(tmp_path, gzip.compress(raw[: 6 * _MEMBER_SPAN + 100]))


def test_strict_check_refuses_a_cut_after_the_last_member(tmp_path: Path) -> None:
    raw = _raw_tar(_databases_names())
    _assert_unreadable(tmp_path, gzip.compress(raw[: _MEMBER_COUNT * _MEMBER_SPAN]))


def test_strict_check_refuses_an_empty_file(tmp_path: Path) -> None:
    _assert_unreadable(tmp_path, b"")


def test_strict_check_refuses_an_archive_without_a_databases_folder(tmp_path: Path) -> None:
    with pytest.raises(UpError, match="no databases folder"):
        _verify(tmp_path, gzip.compress(_raw_tar(["other/a", "other/b"])))


def test_strict_check_accepts_no_cut_copy_of_a_small_archive(tmp_path: Path) -> None:
    packed = gzip.compress(_raw_tar(_databases_names(3)))
    for length in range(len(packed)):
        _assert_unreadable(tmp_path, packed[:length])
    _verify(tmp_path, packed)


def test_strict_check_accepts_a_gnu_archive_with_a_long_name(tmp_path: Path) -> None:
    long_name = "databases/" + "n" * 120 + "/file"
    raw = _raw_tar([long_name, "databases/short"], fmt=tarfile.GNU_FORMAT)
    assert b"././@LongLink" in raw
    _verify(tmp_path, gzip.compress(raw))


def test_strict_check_accepts_a_pax_archive(tmp_path: Path) -> None:
    long_name = "databases/" + "p" * 150
    _verify(tmp_path, gzip.compress(_raw_tar([long_name], fmt=tarfile.PAX_FORMAT)))


def test_strict_check_reads_a_base_256_size_over_8_gib(monkeypatch: pytest.MonkeyPatch) -> None:
    size = 9 * 1024**3 + 1
    info = tarfile.TarInfo("databases/big")
    info.size = size
    header = info.tobuf(tarfile.GNU_FORMAT, "utf-8", "surrogateescape")[:512]
    assert header[124] & 0x80  # base-256 form: the octal field is too small
    assert tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape").size == size
    assert neo4j_upgrade.padded_size(size) == (size // 512 + 1) * 512
    assert neo4j_upgrade.padded_size(1024) == 1024
    skipped: list[int] = []
    monkeypatch.setattr(neo4j_upgrade, "_skip_exact", lambda _stream, count: skipped.append(count))
    assert neo4j_upgrade._walk_tar(io.BytesIO(header + bytes(512))) is True
    assert skipped == [neo4j_upgrade.padded_size(size)]


def test_data_tar_is_written_without_a_docker_log(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)

    guided_start(world.compose_file, world.env)

    argv = next(call for call in world.fake.calls if _call_kind(call) == "run-tar")
    assert argv[argv.index("--log-driver") + 1] == "none"


# --- 11. failures before the start bring the old Neo4j back (B2, B3, L8, L11)


def _text(world: World) -> str:
    return "\n".join(world.lines)


def test_interrupted_stop_still_restarts_the_old_container(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    world.fake.stop_interrupts = True

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert container.running is True
    assert container.stopping is False
    assert "was started again" in _text(world)
    assert "the data was not converted" in _text(world)
    assert world.compose_file.read_bytes() == original
    assert world.fake.up_calls == []
    assert [_call_kind(a) for a in world.fake.calls].count("stop") == 2


def test_restart_that_does_not_take_says_neo4j_is_stopped(tmp_path: Path) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)
    world.fake.stop_interrupts = True
    world.fake.start_noop = True

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert container.running is False
    text = _text(world)
    assert "Neo4j is stopped" in text
    assert f"docker start {_CONTAINER_NAME}" in text
    assert "was started again" not in text
    assert "the data was not converted" in text


def test_second_ctrl_c_during_restart_says_neo4j_may_be_stopped(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)
    world.fake.stop_interrupts = True
    world.fake.interrupt_on_start = True

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    text = _text(world)
    assert "may still be stopped" in text
    assert f"docker start {_CONTAINER_NAME}" in text
    assert "was started again" not in text


def test_failed_compose_write_restarts_old_container_without_going_back_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    real_replace = os.replace

    def _replace(src: str | Path, dst: str | Path) -> None:
        if Path(dst) == world.compose_file:
            raise PermissionError("locked by another program")
        real_replace(src, dst)

    monkeypatch.setattr(neo4j_upgrade.os, "replace", _replace)

    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, world.env)

    message = str(caught.value)
    assert "cannot write" in message
    assert "the data was not converted" in message
    assert "was started again" in message
    assert "going back" not in message.lower()
    assert container.running is True
    assert world.compose_file.read_bytes() == original
    assert world.fake.up_calls == []
    assert not _has_call(world.fake, "up")
    assert list(world.state_dir.glob(".docker-compose.yml.*.tmp")) == []


def test_unwritable_compose_folder_stops_before_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)

    def _no_temp(**_kwargs: object) -> tuple[int, str]:
        raise PermissionError("read-only folder")

    monkeypatch.setattr(neo4j_upgrade.tempfile, "mkstemp", _no_temp)

    with pytest.raises(UpError, match="cannot write in the folder"):
        guided_start(world.compose_file, world.env)

    assert world.questions == []
    _assert_refused_without_changes(world, original)


def test_ctrl_c_while_editing_the_image_restarts_the_old_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)

    def _interrupt(_compose_file: Path, _image: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(neo4j_upgrade, "apply_image_edit", _interrupt)

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert container.running is True
    assert "was started again" in _text(world)
    assert world.fake.up_calls == []


def _interrupt_after_edit(
    monkeypatch: pytest.MonkeyPatch, also: Callable[[Path], None] = lambda _path: None
) -> None:
    """Ctrl-C right after the real image edit was written."""
    real_edit = neo4j_upgrade.apply_image_edit

    def _edit(compose_file: Path, image: str) -> None:
        real_edit(compose_file, image)
        assert NEW_NEO4J_IMAGE.encode() in compose_file.read_bytes()
        also(compose_file)
        raise KeyboardInterrupt

    monkeypatch.setattr(neo4j_upgrade, "apply_image_edit", _edit)


def test_ctrl_c_after_the_image_edit_puts_the_compose_file_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    _interrupt_after_edit(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert world.compose_file.read_bytes() == original
    assert container.running is True
    assert "was started again" in _text(world)
    assert "may still name" not in _text(world)
    assert world.fake.up_calls == []


def test_second_ctrl_c_during_restart_still_leaves_the_compose_file_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    world.fake.interrupt_on_start = True
    _interrupt_after_edit(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert world.compose_file.read_bytes() == original
    assert "may still be stopped" in _text(world)


def test_a_compose_file_changed_by_someone_else_is_kept_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)

    def _someone_else(compose_file: Path) -> None:
        compose_file.write_bytes(compose_file.read_bytes() + b"# mine\n")

    _interrupt_after_edit(monkeypatch, _someone_else)

    with pytest.raises(KeyboardInterrupt):
        guided_start(world.compose_file, world.env)

    assert world.compose_file.read_bytes().endswith(b"# mine\n")
    assert f"may still name {NEW_NEO4J_IMAGE}" in _text(world)
    assert container.running is True


def _port_busy_from_call(world: World, first_busy_call: int) -> UpgradeEnv:
    calls: list[int] = []

    def _busy(_host: str, _port: int) -> bool:
        calls.append(1)
        return len(calls) >= first_busy_call

    return replace(world.env, port_in_use=_busy)


def test_port_busy_after_the_yes_stops_before_any_stop(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    _old_stack(world.fake)
    env = _port_busy_from_call(world, 2)

    with pytest.raises(UpError, match="still answering"):
        guided_start(world.compose_file, env)

    assert len(world.questions) == 1
    _assert_refused_without_changes(world, original)


def test_port_busy_after_the_backup_restarts_the_old_container(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    env = _port_busy_from_call(world, 3)

    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, env)

    assert "still answering" in str(caught.value)
    assert "was started again" in str(caught.value)
    assert container.running is True
    assert world.compose_file.read_bytes() == original
    assert world.fake.up_calls == []
    assert _has_call(world.fake, "run-tar")


def test_another_container_on_the_data_blocks_the_restart(tmp_path: Path) -> None:
    world = _world(tmp_path)
    container = _old_stack(world.fake)

    def _other_appears() -> None:
        world.fake.add_container(
            cid="other-container",
            name="menhir-neo4j-other",
            running=True,
            started_at="2026-12-29T12:30:00Z",
            project="other",
            service="db",
        )

    world.fake.on_tar = _other_appears

    with pytest.raises(UpError) as caught:
        guided_start(world.compose_file, world.env)

    message = str(caught.value)
    assert "menhir-neo4j-other is running on the same data" in message
    assert "the stopped Neo4j container" not in message
    assert "Neo4j is stopped" in message
    assert container.running is False
    assert container.id not in _started_ids(world.fake)


def test_progress_lines_come_in_order(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)

    guided_start(world.compose_file, world.env)

    wanted = ["stopping the Neo4j container", "backing up the Neo4j data", "checking the backup"]
    positions = [
        next(i for i, line in enumerate(world.lines) if line.startswith(text)) for text in wanted
    ]
    positions.append(
        next(
            i
            for i, line in enumerate(world.lines)
            if line.startswith("starting ") and line.endswith("...")
        )
    )
    assert positions == sorted(positions)
    assert len(set(positions)) == 4


def test_service_container_without_a_data_mount_in_compose_is_refused(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    world.fake.add_container(
        cid=_OLD_CONTAINER_ID, running=False, exit_code=0, started_at=_RUNNING_STARTED
    )
    world.fake.compose_mounts = []

    with pytest.raises(UpError, match="mounts nothing at /data"):
        guided_start(world.compose_file, world.env)

    assert world.fake.up_calls == []
    assert not _has_call(world.fake, "up")


def test_env_file_outside_the_state_folder_is_copied_into_the_backup(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _old_stack(world.fake)
    outside = tmp_path / "elsewhere" / "outside.env"
    outside.parent.mkdir()
    outside.write_text("NEO4J_PASSWORD=outside\n", encoding="utf-8")

    guided_start(world.compose_file, replace(world.env, env_file=outside))

    assert (world.backup_folder / "outside.env").read_text(encoding="utf-8") == "NEO4J_PASSWORD=outside\n"
    assert (world.backup_folder / "docker-compose.yml").is_file()


def test_container_known_only_by_compose_labels_is_the_own_container(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.fake.volumes[_VOLUME] = True
    container = world.fake.add_container(
        cid=_OLD_CONTAINER_ID, name="menhir-neo4j-renamed", running=True, tarball=_OLD_TARBALL
    )

    guided_start(world.compose_file, world.env)

    assert _has_call(world.fake, "run-tar")
    assert world.fake.up_calls != []
    assert container.id in [argv[-1] for argv in world.fake.calls if _call_kind(argv) == "stop"]


def test_existing_backup_folder_is_never_reused(tmp_path: Path) -> None:
    world = _world(tmp_path)
    original = world.compose_file.read_bytes()
    container = _old_stack(world.fake)
    world.backup_folder.mkdir()
    sentinel = world.backup_folder / "keep.txt"
    sentinel.write_text("mine\n", encoding="utf-8")

    with pytest.raises(UpError, match="already exists"):
        guided_start(world.compose_file, world.env)

    assert sentinel.read_text(encoding="utf-8") == "mine\n"
    assert sorted(path.name for path in world.backup_folder.iterdir()) == ["keep.txt"]
    assert container.running is True
    assert world.compose_file.read_bytes() == original
    assert world.fake.up_calls == []


class _TtyStdin:
    @staticmethod
    def isatty() -> bool:
        return True


def test_real_start_compose_neo4j_runs_the_whole_upgrade_through_the_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real `up.start_compose_neo4j` wiring: only docker, the terminal and the port are faked."""
    from menhir.cli import up
    from menhir.infrastructure import paths

    world = _world(tmp_path)
    container = _old_stack(world.fake)
    outside: list[list[str]] = []

    def _docker(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[:1] != ["docker"]:
            outside.append(argv)
        return world.fake.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", _docker)
    monkeypatch.setitem(compose_neo4j_up.__kwdefaults__, "run", _docker)
    monkeypatch.setattr(paths, "state_dir", lambda: world.state_dir)
    monkeypatch.setenv("ENV_FILE", str(world.state_dir / ".env"))
    monkeypatch.setattr(up.typer, "confirm", lambda _question, default=False: True)
    monkeypatch.setattr(up.sys, "stdin", _TtyStdin())
    monkeypatch.setattr(up, "_port_in_use", lambda _host, _port: False)

    result = up.start_compose_neo4j(world.state_dir, host="127.0.0.1", port=8123)

    assert outside == []
    assert result.upgraded is True
    assert result.backup is not None and result.backup.exists()
    assert world.fake.up_images == [NEW_NEO4J_IMAGE]
    assert container.tarball == _NEW_TARBALL
    assert "starting " in capsys.readouterr().out


def test_announce_names_an_unknown_image(tmp_path: Path) -> None:
    world = _world(tmp_path, image="registry.example/neo4j:2026.11.0")
    _old_stack(world.fake)

    guided_start(world.compose_file, world.env)

    assert any(
        "registry.example/neo4j:2026.11.0" in line and "converts" in line for line in world.lines
    )
