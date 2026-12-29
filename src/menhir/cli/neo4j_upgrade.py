"""Start the compose Neo4j service, and upgrade Neo4j 5 data only after a yes and a verified backup.

Read the facts, decide, then ask, stop, back up, change the image and start. Every docker call goes
through the injected ``run`` with an argument list only. Anything that must stop is an `UpError`.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import IO, Literal, NoReturn, Protocol

from menhir.cli.cli_setup_envwrite import _GENERATED_COMPOSE
from menhir.cli.up_error import UpError
from menhir.infrastructure.neo4j_version import MIN_NEO4J_VERSION

# --------------------------------------------------------------------------- types

Run = Callable[..., subprocess.CompletedProcess[str]]
VolumeCheck = Callable[[str, Run], bool]
ImageClass = Literal["old", "ok", "unknown"]
DataKind = Literal["volume", "bind"]


class _DiskUsage(Protocol):
    """The `free` field of `shutil.disk_usage`."""

    free: int


class _Refusal(UpError):
    """A stop that `--check` can describe."""


# --------------------------------------------------------------------------- constants


def _generated_image() -> str:
    """The `image:` value of the bundled compose file: the one place the new image is named."""
    match = re.search(r"^\s*image:\s*(\S+)\s*$", _GENERATED_COMPOSE, re.MULTILINE)
    if match is None:
        raise RuntimeError("the bundled compose file has no image line")
    return match.group(1)


#: The compose image a guided upgrade sets; messages name it too.
NEW_NEO4J_IMAGE = _generated_image()
#: The manual upgrade and rollback steps.
DOCS_MOVING_FROM_5 = "docs/post-install.md, 'Moving from Neo4j 5'"

_ZERO_TIME = "0001-01-01T00:00:00Z"
_SERVICE = "neo4j"
_IMAGE_REPO = "neo4j"
_DATA_TARGET = "/data"
_NEO4J_DATA_LINK = "/var/lib/neo4j/data"
_LABEL_SERVICE = "com.docker.compose.service"
_LABEL_PROJECT = "com.docker.compose.project"
_DATA_PROBE = (
    "if test -d /data/databases -o -d /data/transactions; "
    "then echo DATA; else echo NODATA; fi"
)
# A tag starts with `<major>` and optionally `.<minor>`, then a separator or nothing.
_TAG_NUMBERS = re.compile(r"^(\d+)(?:\.(\d+))?(?:[.+-]|$)")
_TARBALL_NUMBERS = re.compile(r"neo4j-(?:community|enterprise)-(\d+)\.(\d+)")

_DATA_TAR = "neo4j-data.tar.gz"
_DATA_TAR_PARTIAL = "neo4j-data.tar.gz.partial"
_READ_CHUNK = 1024 * 1024
_RESTART_POLLS = 5
_RESTART_POLL_SECONDS = 1.0
_TAR_BLOCK = 512
_ZERO_BLOCK = bytes(_TAR_BLOCK)
_NAME_RECORD_MAX = 1024 * 1024
# Header types that carry a name for the next member instead of being a member.
_NAME_TYPES = (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE, tarfile.XGLTYPE, b"X")
_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_IMAGE_LINE = re.compile(r"""^\s*image:\s*["']?neo4j:5[^\s"']*["']?\s*(?:#.*)?$""")
_IMAGE_PARTS = re.compile(
    r"""^(?P<prefix>\s*image:\s*)(?P<quote>["']?)(?P<value>neo4j:5[^\s"']*)(?P=quote)(?P<suffix>\s*(?:#.*)?)$"""
)
_OLD_COMMUNITY = re.compile(r"^neo4j:5(?:-community|\.\d+\.\d+(?:-community)?)$")
_FRACTION = re.compile(r"\.(\d+)(?=[+-]|$)")
# Docker Desktop spellings of a host path, e.g. `/host_mnt/c/x` or `/run/desktop/mnt/host/c/x`.
_HOST_MNT_LETTER = re.compile(r"^/(?:host_mnt|run/desktop/mnt/host)/([A-Za-z])(/.*)?$")
_HOST_MNT_PLAIN = re.compile(r"^/host_mnt(/.*)$")

# --------------------------------------------------------------------------- dataclasses


@dataclass(frozen=True)
class ComposeTarget:
    """The compose service `neo4j`: what it starts and which data it mounts at /data."""

    compose_file: Path
    project: str
    image: str
    container_name: str | None
    # 'volume' with the real docker volume name, 'bind' with the host path, None when /data is unmounted.
    data_kind: DataKind | None
    data_source: str | None


@dataclass(frozen=True)
class ContainerInfo:
    """U1.4: one container that is about the target's data, running or not."""

    id: str
    name: str
    running: bool
    exit_code: int
    started_at: str
    version: tuple[int, int] | None  # from NEO4J_TARBALL; None when unreadable
    is_own: bool
    started_time: datetime | None = None  # UTC; None when the container never started
    elsewhere: bool = False  # mounts the target's data only at a destination other than /data

    @property
    def ran(self) -> bool:
        """True when the container has ever started."""
        return self.running or self.started_time is not None


@dataclass(frozen=True)
class DataFacts:
    """Everything `decide` needs. `volume_exists` means there was a data source to look at."""

    target: ComposeTarget
    has_data: bool
    volume_exists: bool
    containers: tuple[ContainerInfo, ...]
    proven_new: bool


class Decision(StrEnum):
    """What `menhir up --compose-neo4j` may do with a set of facts."""

    START = "start"
    START_AFTER_IMAGE_EDIT = "start_after_image_edit"
    GUIDED_UPGRADE = "guided_upgrade"


# --------------------------------------------------------------------------- docker calls


def _docker_run(run: Run, argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a docker command with an argument list only; missing docker is an UpError."""
    try:
        return run(argv, text=True, capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise UpError("docker is not on PATH; install Docker or point NEO4J_URI at an existing Neo4j.") from exc


def _docker(run: Run, argv: list[str]) -> str:
    """Run a docker command that must succeed: its stdout, or UpError with the last stderr line."""
    result = _docker_run(run, argv)
    if result.returncode != 0:
        raise UpError(f"{' '.join(argv[:2])} failed: {_last_line(result)}")
    return result.stdout


def _last_line(result: subprocess.CompletedProcess[str]) -> str:
    """The last line docker printed, or the exit code when it printed nothing."""
    detail = (result.stderr or result.stdout or "").strip().splitlines()
    return detail[-1] if detail else f"exit {result.returncode}"


def _map_of(value: object) -> dict[str, object]:
    """`value` when it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def _as_int(value: object) -> int:
    return value if isinstance(value, int) else 0


# --------------------------------------------------------------------------- U1.1 target


def read_target(compose_file: Path, run: Run) -> ComposeTarget:
    """U1.1: read the compose service `neo4j`: image, container name and its /data mount."""
    config = _compose_config(compose_file, run)
    service = _neo4j_service(config, compose_file)
    project = str(config.get("name") or compose_file.parent.name)
    kind, source = _data_mount(service, config, project)
    image = service.get("image")
    name = service.get("container_name")
    return ComposeTarget(
        compose_file=compose_file,
        project=project,
        image=image if isinstance(image, str) else "",
        container_name=name if isinstance(name, str) and name else None,
        data_kind=kind,
        data_source=source,
    )


def _compose_config(compose_file: Path, run: Run) -> dict[str, object]:
    """`docker compose -f <file> config --format json` as a JSON object."""
    argv = ["docker", "compose", "-f", str(compose_file), "config", "--format", "json"]
    stdout = _docker(run, argv)
    try:
        config = json.loads(stdout)
    except ValueError as exc:
        raise UpError(f"docker compose config for {compose_file} is not JSON: {exc}") from exc
    if not isinstance(config, dict):
        raise UpError(f"docker compose config for {compose_file} is not a JSON object.")
    return config


def _neo4j_service(config: dict[str, object], compose_file: Path) -> dict[str, object]:
    """The `neo4j` service block of a rendered compose config."""
    service = _map_of(config.get("services")).get(_SERVICE)
    if not isinstance(service, dict):
        raise UpError(f"{compose_file} has no compose service named '{_SERVICE}'.")
    return service


def _data_mount(
    service: dict[str, object], config: dict[str, object], project: str
) -> tuple[DataKind | None, str | None]:
    """(kind, source) of the service mount with target /data, or (None, None) without one."""
    mounts = service.get("volumes")
    if not isinstance(mounts, list):
        return None, None
    _refuse_unreadable_mounts(mounts)
    for entry in mounts:
        if not isinstance(entry, dict):
            continue
        if _container_path(entry.get("target")) != _DATA_TARGET:
            continue
        kind = entry.get("type")
        source = entry.get("source")
        if not isinstance(source, str) or not source:
            continue
        if kind == "bind":
            return "bind", source
        if kind == "volume":
            return "volume", _volume_name(config, source, project)
    return None, None


def _volume_name(config: dict[str, object], source: str, project: str) -> str:
    """The real docker volume name: the declared `name`, else `<project>_<source>`."""
    declared = _map_of(_map_of(config.get("volumes")).get(source)).get("name")
    if isinstance(declared, str) and declared:
        return declared
    return f"{project}_{source}"


def _container_path(value: object) -> str:
    """A path inside a container, without a trailing slash, for comparison."""
    return str(value or "").rstrip("/")


def _refuse_unreadable_mounts(mounts: list[object]) -> None:
    """Stop on the first service mount this command cannot read safely."""
    for entry in mounts:
        if not isinstance(entry, dict):
            continue
        reason = _unreadable_reason(entry)
        if reason is not None:
            raise _Refusal(reason)


def _unreadable_reason(entry: dict[str, object]) -> str | None:
    """Why one mount entry cannot be read safely, or None when it can."""
    target = _container_path(entry.get("target"))
    if target == _DATA_TARGET and _has_subpath(entry):
        return _unreadable_mount_text(entry, target, "the mount uses a subpath")
    if target.startswith(f"{_DATA_TARGET}/"):
        return _unreadable_mount_text(entry, target, f"it mounts a folder inside {_DATA_TARGET}")
    if _is_neo4j_data_path(target):
        return _unreadable_mount_text(entry, target, "it mounts the data at another path")
    return None


def _has_subpath(entry: dict[str, object]) -> bool:
    """True when the mount's volume object asks for a subpath of the volume."""
    return bool(_map_of(entry.get("volume")).get("subpath"))


def _is_neo4j_data_path(target: str) -> bool:
    """True for the Neo4j home data path, mounted whole or below it."""
    return target == _NEO4J_DATA_LINK or target.startswith(f"{_NEO4J_DATA_LINK}/")


def _unreadable_mount_text(entry: dict[str, object], target: str, reason: str) -> str:
    """The stop for one mount, naming its source and target and what is unreadable."""
    source = str(entry.get("source") or "nothing")
    return (
        f"the {_SERVICE} service mounts {source} at {target}, which this command cannot "
        f"read safely ({reason}; it needs the data folder mounted whole at {_DATA_TARGET}); "
        f"see {DOCS_MOVING_FROM_5}"
    )


# --------------------------------------------------------------------------- U1.2 image


def classify_image(image: str) -> ImageClass:
    """U1.2: 'old' when the reference is clearly below the minimum, 'ok' at/above it, else 'unknown'."""
    tag = _image_tag(image)
    if tag is None:
        return "unknown"
    numbers = _TAG_NUMBERS.match(tag)
    if numbers is None:
        return "unknown"
    major = int(numbers.group(1))
    if major < MIN_NEO4J_VERSION[0]:
        # Major alone decides: neo4j:5 and neo4j:5-community are old without a minor.
        return "old"
    if numbers.group(2) is None:
        return "unknown"  # `2026` or `2026-community`: the minor is not named
    minor = int(numbers.group(2))
    return "ok" if (major, minor) >= MIN_NEO4J_VERSION else "old"


def _image_tag(image: str) -> str | None:
    """The tag of a plain `neo4j` reference; None for variables, digests and other repos."""
    if "$" in image:
        return None
    reference = image.split("@", 1)[0]
    for prefix in ("docker.io/", "library/"):
        if reference.startswith(prefix):
            reference = reference[len(prefix):]
    repo, separator, tag = reference.partition(":")
    if repo != _IMAGE_REPO or not separator or not tag or ":" in tag:
        return None
    return tag


# --------------------------------------------------------------------------- U1.3, U1.5 data


def volume_exists(name: str, run: Run) -> bool:
    """True when a docker volume with exactly this name exists. A docker error is an UpError."""
    stdout = _docker(run, ["docker", "volume", "ls", "--format", "{{.Name}}"])
    return any(line.strip() == name for line in stdout.splitlines())


def ensure_image(image: str, run: Run) -> None:
    """Pull `image` unless it is already local, so a pull failure stops us before anything else."""
    if _docker_run(run, ["docker", "image", "inspect", image]).returncode == 0:
        return
    _docker(run, ["docker", "pull", image])


def has_data(
    target: ComposeTarget, image: str, run: Run, volume_exists: VolumeCheck = volume_exists
) -> bool:
    """U1.3: look inside the target's data read-only. A missing volume is 'no data', never created."""
    if target.data_source is None:
        return False
    if target.data_kind == "volume" and not volume_exists(target.data_source, run):
        return False
    result = _docker_run(run, _probe_argv(target, image))
    return _probe_has_data(result)


def _probe_has_data(result: subprocess.CompletedProcess[str]) -> bool:
    """True for a DATA marker, False for NODATA; anything else stops with the detail."""
    marker = result.stdout.strip()
    if result.returncode != 0 or marker not in ("DATA", "NODATA"):
        raise UpError(f"looking for a database in /data failed: {_last_line(result)}")
    return marker == "DATA"


def _probe_argv(target: ComposeTarget, image: str) -> list[str]:
    """`docker run` argv that tests /data for a database without writing to it."""
    return [
        "docker", "run", "--rm",
        "-v", f"{target.data_source}:/data:ro",
        "--entrypoint", "sh", image,
        "-c", _DATA_PROBE,
    ]


def _data_source_exists(target: ComposeTarget, run: Run) -> bool:
    """True when there is something to look at: a listed named volume, or any bind path."""
    if target.data_kind == "bind":
        return True
    if target.data_kind == "volume" and target.data_source:
        return volume_exists(target.data_source, run)
    return False


# --------------------------------------------------------------------------- U1.4 containers


def find_containers(target: ComposeTarget, run: Run) -> tuple[ContainerInfo, ...]:
    """U1.4: containers (running or not) that mount the target's data at /data.

    A running container that mounts the data only elsewhere is kept too, with `elsewhere`
    set, so `decide` refuses it. Without a /data mount in the compose file only the
    service's own containers are kept, so the caller can still see that one exists.
    """
    ids = _docker(run, ["docker", "ps", "-a", "-q", "--no-trunc"]).split()
    if not ids:
        return ()
    infos = (_container_info(entry, target) for entry in _inspect_containers(run, ids))
    return tuple(info for info in infos if info is not None)


def _inspect_containers(run: Run, ids: list[str]) -> list[dict[str, object]]:
    """`docker inspect` of every id, as JSON objects."""
    stdout = _docker(run, ["docker", "inspect", *ids])
    try:
        data = json.loads(stdout)
    except ValueError as exc:
        raise UpError(f"docker inspect returned no JSON: {exc}") from exc
    if not isinstance(data, list):
        raise UpError("docker inspect did not return a list of containers.")
    return [entry for entry in data if isinstance(entry, dict)]


def _container_info(entry: dict[str, object], target: ComposeTarget) -> ContainerInfo | None:
    """Describe one inspected container, or None when it is not about the target's data."""
    config = _map_of(entry.get("Config"))
    own = _is_own(entry, config, target)
    elsewhere = _classify(entry, target, own)
    if elsewhere is None:
        return None
    state = _map_of(entry.get("State"))
    name = _container_name(entry)
    started_at = str(state.get("StartedAt") or _ZERO_TIME)
    return ContainerInfo(
        id=str(entry.get("Id") or ""),
        name=name,
        running=bool(state.get("Running", False)),
        exit_code=_as_int(state.get("ExitCode")),
        started_at=started_at,
        version=_tarball_version(config.get("Env")),
        is_own=own,
        started_time=_started_time(started_at, name),
        elsewhere=elsewhere,
    )


def _started_time(started_at: str, name: str) -> datetime | None:
    """U1.4: the UTC start time; an unreadable one is an UpError naming the container."""
    try:
        return _parse_started(started_at)
    except UpError as exc:
        raise UpError(f"the container {name}: {exc}") from exc


def _parse_started(value: str) -> datetime | None:
    """U1.4: the UTC time of an RFC 3339 `StartedAt`; empty or the zero time mean never started."""
    if not value or value == _ZERO_TIME:
        return None
    try:
        return datetime.fromisoformat(_iso_seconds(value))
    except ValueError as exc:
        raise UpError(f"cannot read the start time {value!r}") from exc


def _iso_seconds(value: str) -> str:
    """RFC 3339 with nanoseconds and `Z` as `datetime.fromisoformat` reads it, fraction cut to 6."""
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    return _FRACTION.sub(lambda match: "." + match.group(1)[:6], text, count=1)


def _classify(entry: dict[str, object], target: ComposeTarget, own: bool) -> bool | None:
    """False: evidence at /data; True: the data is mounted elsewhere; None: not about this data."""
    if target.data_kind is None:
        return False if own else None
    if _uses_data(entry, target):
        return False
    if own and _is_running(entry):
        raise _Refusal(_own_data_mismatch(entry, target))
    if _is_running(entry) and _mounts_elsewhere(entry, target):
        return True
    return None


def _is_running(entry: dict[str, object]) -> bool:
    """True when the inspected container is running."""
    return bool(_map_of(entry.get("State")).get("Running", False))


def _own_data_mismatch(entry: dict[str, object], target: ComposeTarget) -> str:
    """Why an own running container on other data stops us, and what the user can do."""
    name = _container_name(entry) or str(entry.get("Id") or "")
    return (
        f"the container {name} is running, but its {_DATA_TARGET} mount is "
        f"{_data_mount_text(entry)}, not {target.data_source}; "
        f"run `docker stop {name}` and run this command again."
    )


def _data_mount_text(entry: dict[str, object]) -> str:
    """What the container mounts at /data: a volume name, a bind source, or 'nothing'."""
    for mount in _mounts(entry):
        if _container_path(mount.get("Destination")) == _DATA_TARGET:
            return _mount_text(mount)
    return "nothing"


def _mount_text(mount: dict[str, object]) -> str:
    """The name of a volume mount, the source of a bind mount, or 'nothing'."""
    key = "Name" if _mount_field(mount, "Type") == "volume" else "Source"
    return _mount_field(mount, key) or "nothing"


def _mounts(entry: dict[str, object]) -> list[dict[str, object]]:
    """The container's mounts, as JSON objects."""
    mounts = entry.get("Mounts")
    if not isinstance(mounts, list):
        return []
    return [mount for mount in mounts if isinstance(mount, dict)]


def _uses_data(entry: dict[str, object], target: ComposeTarget) -> bool:
    """True when one of the container's mounts maps the target's data onto /data."""
    return any(_mount_matches(mount, target) for mount in _mounts(entry))


def _mounts_elsewhere(entry: dict[str, object], target: ComposeTarget) -> bool:
    """True when the target's data is mounted at a destination other than /data."""
    return any(
        _container_path(mount.get("Destination")) != _DATA_TARGET
        and _mount_matches_source(mount, target)
        for mount in _mounts(entry)
    )


def _mount_matches(mount: dict[str, object], target: ComposeTarget) -> bool:
    """True when this one mount is the target's data at /data."""
    if _container_path(mount.get("Destination")) != _DATA_TARGET:
        return False
    return _mount_matches_source(mount, target)


def _mount_matches_source(mount: dict[str, object], target: ComposeTarget) -> bool:
    """True when this mount carries the target's data: same volume name or same host path."""
    if target.data_kind is None or not target.data_source:
        return False
    if target.data_kind == "volume":
        return _mount_field(mount, "Name") == target.data_source
    return _normalise_path(_mount_field(mount, "Source")) == _normalise_path(target.data_source)


def _mount_field(mount: dict[str, object], key: str) -> str:
    value = mount.get(key)
    return value if isinstance(value, str) else ""


def _normalise_path(value: object) -> str:
    """A host path for comparison: Docker Desktop spellings mapped, real path, forward slashes."""
    text = str(value or "").replace("\\", "/")
    if not text:
        return ""
    real = os.path.realpath(_map_host_mnt(text))
    return os.path.normcase(real).replace("\\", "/").rstrip("/")


def _map_host_mnt(text: str) -> str:
    """Docker Desktop host path spellings mapped to the plain host path."""
    letter = _HOST_MNT_LETTER.match(text)
    if letter is not None:
        return f"{letter.group(1)}:{letter.group(2) or ''}"
    plain = _HOST_MNT_PLAIN.match(text)
    if plain is not None:
        return plain.group(1)
    return text


def _container_name(entry: dict[str, object]) -> str:
    """The container name as `docker ps` shows it (inspect prefixes a slash)."""
    return str(entry.get("Name") or "").lstrip("/")


def _tarball_version(env: object) -> tuple[int, int] | None:
    """(major, minor) from the container's NEO4J_TARBALL env var, or None when unreadable."""
    if not isinstance(env, list):
        return None
    for item in env:
        if isinstance(item, str) and item.startswith("NEO4J_TARBALL="):
            match = _TARBALL_NUMBERS.search(item)
            if match is not None:
                return (int(match.group(1)), int(match.group(2)))
    return None


def _is_own(entry: dict[str, object], config: dict[str, object], target: ComposeTarget) -> bool:
    """True when the container belongs to this compose file's `neo4j` service."""
    labels = _map_of(config.get("Labels"))
    if labels.get(_LABEL_SERVICE) == _SERVICE and labels.get(_LABEL_PROJECT) == target.project:
        return True
    return target.container_name is not None and _container_name(entry) == target.container_name


def last_openers(containers: tuple[ContainerInfo, ...]) -> tuple[ContainerInfo, ...]:
    """U1.4: the containers that opened this data last: the running ones, else the latest started."""
    evidence = tuple(container for container in containers if not container.elsewhere)
    running = tuple(container for container in evidence if container.running)
    return running if running else _latest_ran(evidence)


def _latest_ran(containers: tuple[ContainerInfo, ...]) -> tuple[ContainerInfo, ...]:
    """The containers that ran with the latest start time (all that tie); empty when none ran."""
    ran = tuple(container for container in containers if container.ran)
    times = [container.started_time for container in ran if container.started_time is not None]
    if not times:
        return ()
    latest = max(times)
    return tuple(container for container in ran if container.started_time == latest)


def is_proven_new(containers: tuple[ContainerInfo, ...]) -> bool:
    """U1.4: every last opener is known to be Neo4j 2026.11+; an empty tuple proves nothing."""
    openers = last_openers(containers)
    return bool(openers) and all(
        container.version is not None and container.version >= MIN_NEO4J_VERSION
        for container in openers
    )


# --------------------------------------------------------------------------- U1 + U2 gather / decide


def reading_image(target: ComposeTarget) -> str:
    """U1.5: the image that will be started: the new one when an old reference gets edited (U4)."""
    return NEW_NEO4J_IMAGE if classify_image(target.image) == "old" else target.image


def gather(compose_file: Path, run: Run) -> DataFacts:
    """U1: read the target and its facts. A fresh install pulls nothing and probes nothing."""
    target = read_target(compose_file, run)
    source_exists = _data_source_exists(target, run)
    image = reading_image(target)
    if source_exists:
        ensure_image(image, run)
    found = has_data(target, image, run) if source_exists else False
    containers = find_containers(target, run)
    return DataFacts(
        target=target,
        has_data=found,
        volume_exists=source_exists,
        containers=containers,
        proven_new=is_proven_new(containers),
    )


def decide(facts: DataFacts) -> Decision:
    """U2: what `menhir up --compose-neo4j` may do here. Every stop is an UpError."""
    _refuse_foreign_running(facts.containers)
    if facts.target.data_kind is None:
        _refuse_unmounted_service(facts)
        return Decision.START
    if not facts.has_data:
        return Decision.START_AFTER_IMAGE_EDIT if classify_image(facts.target.image) == "old" else Decision.START
    if facts.proven_new:
        _refuse_old_image(facts.target)
        return Decision.START
    # Not proven: an old, unknown or already new image ends in the same guided upgrade.
    return Decision.GUIDED_UPGRADE


def _refuse_foreign_running(containers: tuple[ContainerInfo, ...]) -> None:
    """Stop when another running container already uses this data: two writers corrupt it."""
    for container in containers:
        if container.running and (not container.is_own or container.elsewhere):
            raise UpError(
                f"the container {container.name or container.id} is running and uses the same Neo4j data; "
                "stop it (docker stop) and run this command again."
            )


def _refuse_unmounted_service(facts: DataFacts) -> None:
    """A /data mount is missing while a service container exists: what its data is cannot be told."""
    if facts.containers and not facts.proven_new:
        raise UpError(
            f"{facts.target.compose_file} mounts nothing at /data for service {_SERVICE}, but a container "
            f"of that service exists and is not known to be on Neo4j 2026.11 or newer; "
            f"see {DOCS_MOVING_FROM_5} before starting Neo4j on that data."
        )


def _refuse_old_image(target: ComposeTarget) -> None:
    """The data was already opened by 2026.11+: starting an older image on it would fail."""
    if classify_image(target.image) != "old":
        return
    raise _Refusal(
        f"the data in {target.data_source} was already opened by Neo4j 2026.11 or newer, but "
        f"{target.compose_file} still starts {target.image or 'no image'}; set the image to "
        f"{NEW_NEO4J_IMAGE} ({DOCS_MOVING_FROM_5})."
    )


# --------------------------------------------------------------------------- U4: compose image edit


def _read_compose(compose_file: Path) -> bytes:
    """The compose file's bytes."""
    try:
        return compose_file.read_bytes()
    except OSError as exc:
        raise UpError(f"cannot read {compose_file}: {exc}") from exc


def _compose_lines(data: bytes, compose_file: Path) -> list[str]:
    """The compose file as text lines, line endings kept."""
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise UpError(f"cannot read {compose_file}: {exc}") from exc


def _split_ending(line: str) -> tuple[str, str]:
    """Split one line into its body and its original line ending."""
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _image_line(lines: list[str], compose_file: Path, image: str) -> tuple[int, re.Match[str]]:
    """Find the service's one plain Neo4j 5 Community image line; anything else stops the edit."""
    hits = [i for i, line in enumerate(lines) if _IMAGE_LINE.match(_split_ending(line)[0])]
    if len(hits) != 1:
        found = ", ".join(str(i + 1) for i in hits) or "none"
        raise UpError(
            f"{compose_file} must have exactly one plain 'image: neo4j:5...' line to change "
            f"(lines found: {found}); edit it by hand ({DOCS_MOVING_FROM_5})."
        )
    index = hits[0]
    body, _ending = _split_ending(lines[index])
    parts = _IMAGE_PARTS.match(body)
    if parts is None or _OLD_COMMUNITY.fullmatch(parts.group("value")) is None or parts.group("value") != image:
        raise UpError(
            f"{compose_file} line {index + 1} is not the image of service {_SERVICE} ({image or 'none'}), "
            "or is not a plain Neo4j 5 Community image "
            f"(neo4j:5, neo4j:5-community or neo4j:5.x.y[-community]); edit it by hand ({DOCS_MOVING_FROM_5})."
        )
    return index, parts


def _remove_quietly(path: Path) -> None:
    """Best-effort removal of a temporary file."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_temp(fd: int, data: bytes) -> None:
    """Write all bytes to the descriptor and flush them to disk."""
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_file(path: Path, data: bytes) -> None:
    """Atomically replace the file with a temp file in the same folder, keeping its mode."""
    try:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except OSError as exc:
        raise UpError(f"cannot write {path}: {exc}") from exc
    temp = Path(name)
    try:
        _write_temp(fd, data)
        shutil.copymode(path, temp)
        os.replace(temp, path)
    except OSError as exc:
        _remove_quietly(temp)
        raise UpError(f"cannot write {path}: {exc}") from exc
    except BaseException:
        _remove_quietly(temp)
        raise


def plan_image_edit(compose_file: Path, image: str) -> None:
    """U4: stop unless the service's one Neo4j 5 Community image line can be updated."""
    _image_line(_compose_lines(_read_compose(compose_file), compose_file), compose_file, image)


def _with_new_image(data: bytes, compose_file: Path, image: str) -> bytes:
    """U4: the compose bytes with just the image value replaced by `NEW_NEO4J_IMAGE`."""
    lines = _compose_lines(data, compose_file)
    index, parts = _image_line(lines, compose_file, image)
    _body, ending = _split_ending(lines[index])
    quote = parts.group("quote")
    lines[index] = f"{parts.group('prefix')}{quote}{NEW_NEO4J_IMAGE}{quote}{parts.group('suffix')}{ending}"
    return "".join(lines).encode("utf-8")


def apply_image_edit(compose_file: Path, image: str) -> None:
    """U4: replace just the image value with `NEW_NEO4J_IMAGE`, keeping the rest of the line."""
    _replace_file(compose_file, _with_new_image(_read_compose(compose_file), compose_file, image))


def _undo_image_edit(target: ComposeTarget, original: bytes) -> str:
    """Put the compose file back if it holds exactly our edit; else a warning when it names the new image."""
    compose_file = target.compose_file
    try:
        current = compose_file.read_bytes()
        if current == original or NEW_NEO4J_IMAGE.encode("utf-8") not in current:
            return ""
        if classify_image(target.image) != "old":
            return ""  # the file named a new image before this run; there was no edit
        if current == _with_new_image(original, compose_file, target.image):
            _replace_file(compose_file, original)
            return ""
    except (UpError, OSError):
        pass
    return (
        f"{compose_file} may still name {NEW_NEO4J_IMAGE}; set it back to {target.image} "
        "before starting Neo4j with docker compose; "
    )


# --------------------------------------------------------------------------- sizes


def _data_source(target: ComposeTarget) -> str:
    """The target's data mount, or stop: there is nothing to back up."""
    if not target.data_source:
        raise UpError(f"{target.compose_file} mounts no data at {_DATA_TARGET}; nothing to back up.")
    return target.data_source


def data_size_kb(target: ComposeTarget, image: str, run: Run) -> int:
    """Kilobytes of the target's /data, measured by `du` in a read-only throwaway container."""
    source = _data_source(target)
    argv = [
        "docker", "run", "--rm", "-v", f"{source}:{_DATA_TARGET}:ro",
        "--entrypoint", "du", image, "-sk", _DATA_TARGET,
    ]
    stdout = _docker(run, argv)
    match = re.search(r"\d+", stdout)
    if match is None:
        raise UpError(f"du on {source} reported no size: {stdout.strip() or 'no output'}")
    return int(match.group())


def _walk_error(exc: OSError) -> None:
    """Let os.walk errors reach the caller instead of skipping a subtree."""
    raise exc


def tree_size_kb(path: Path) -> int:
    """Sum of file sizes below *path* (lstat, no symlink following), rounded up to KB."""
    total = 0
    if not path.exists():
        return 0
    try:
        for folder, _dirs, files in os.walk(path, followlinks=False, onerror=_walk_error):
            for name in files:
                total += os.lstat(os.path.join(folder, name)).st_size
    except OSError as exc:
        raise UpError(f"cannot measure {path}: {exc}") from exc
    return (total + 1023) // 1024


def require_free_space(
    data_kb: int,
    state_kb: int,
    backup_parent: Path,
    disk_usage: Callable[[Path], _DiskUsage] = shutil.disk_usage,
) -> None:
    """Stop before the backup when the disk cannot hold the data plus the state copy."""
    need_kb = data_kb + state_kb
    try:
        free_kb = disk_usage(backup_parent).free // 1024
    except OSError as exc:
        raise UpError(f"cannot check free space on {backup_parent}: {exc}") from exc
    if free_kb < need_kb:
        raise UpError(
            f"not enough free disk space for the backup in {backup_parent}: "
            f"need {need_kb / 1024:.1f} MB, free {free_kb / 1024:.1f} MB."
        )


# --------------------------------------------------------------------------- backup folder


def backup_folder_for(state_dir: Path, now: datetime) -> Path:
    """The backup folder next to the state directory, stamped with UTC time."""
    utc = now.astimezone(timezone.utc) if now.tzinfo is not None else now
    return state_dir.parent / f"menhir-backup-{utc.strftime(_STAMP_FORMAT)}"


def create_backup_folder(path: Path) -> None:
    """Create the backup folder exclusively; an existing folder is never reused."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError as exc:
        raise UpError(f"backup folder {path} already exists; move it away and retry.") from exc
    except OSError as exc:
        raise UpError(f"cannot create backup folder {path}: {exc}") from exc


# --------------------------------------------------------------------------- data tar


def _tail(value: bytes | str | None) -> str:
    """The last non-empty output line of a failed command."""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
    lines = text.strip().splitlines()
    return lines[-1] if lines else "no error output"


def write_data_tar(target: ComposeTarget, image: str, folder: Path, run: Run) -> Path:
    """Stream a tar.gz of the target's /data into a new partial file in *folder*."""
    source = _data_source(target)
    partial_path = folder / _DATA_TAR_PARTIAL
    try:
        fd = os.open(partial_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise UpError(f"cannot create {partial_path}: {exc}") from exc
    argv = [
        "docker", "run", "--rm", "--log-driver", "none", "-v", f"{source}:{_DATA_TARGET}:ro",
        "--entrypoint", "tar", image, "czf", "-", "-C", _DATA_TARGET, ".",
    ]
    try:
        with os.fdopen(fd, "wb") as handle:
            result = run(argv, stdout=handle, stderr=subprocess.PIPE, check=False)
    except OSError as exc:
        raise UpError(f"cannot write {partial_path}: {exc}") from exc
    if result.returncode != 0:
        raise UpError(f"docker tar of {source} failed: {_tail(result.stderr)}")
    return partial_path


def _is_databases_member(name: str) -> bool:
    """True for `databases` or anything below it, with or without a leading `./`."""
    cleaned = name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned == "databases" or cleaned.startswith("databases/")


def padded_size(size: int) -> int:
    """The bytes a member's data takes in a tar file: its size rounded up to whole 512 blocks."""
    return -(-size // _TAR_BLOCK) * _TAR_BLOCK


def _read_exact(stream: IO[bytes], count: int) -> bytes:
    """Read exactly *count* bytes in bounded chunks; a short read is an EOFError."""
    parts: list[bytes] = []
    left = count
    while left:
        chunk = stream.read(min(left, _READ_CHUNK))
        if not chunk:
            raise EOFError("the archive ends early")
        parts.append(chunk)
        left -= len(chunk)
    return b"".join(parts)


def _skip_exact(stream: IO[bytes], count: int) -> None:
    """Read and drop exactly *count* bytes in bounded chunks."""
    left = count
    while left:
        chunk = stream.read(min(left, _READ_CHUNK))
        if not chunk:
            raise EOFError("the archive ends early")
        left -= len(chunk)


def _name_record(info: tarfile.TarInfo, stream: IO[bytes]) -> bytes:
    """The text of a long-name or pax record (a small member)."""
    if info.size > _NAME_RECORD_MAX:
        raise tarfile.ReadError("a name record in the archive is too large")
    return _read_exact(stream, padded_size(info.size))[: info.size]


def _pax_path(record: bytes) -> str | None:
    """The `path` of a pax extended header, or None."""
    for line in record.split(b"\n"):
        _length, _sep, field = line.partition(b" ")
        if field.startswith(b"path="):
            return field[5:].decode("utf-8", errors="surrogateescape")
    return None


def _long_name(info: tarfile.TarInfo, record: bytes, pending: str | None) -> str | None:
    """The name a GNU 'L' or pax 'x' record gives the next member; else the one already pending."""
    if info.type == tarfile.GNUTYPE_LONGNAME:
        return record.split(b"\0", 1)[0].decode("utf-8", errors="surrogateescape")
    if info.type == tarfile.XHDTYPE:
        return _pax_path(record) or pending
    return pending


def _has_payload(info: tarfile.TarInfo) -> bool:
    """True when the data blocks of this member follow its header (as `tarfile` reads them)."""
    return info.isreg() or info.type not in tarfile.SUPPORTED_TYPES


def _walk_tar(stream: IO[bytes]) -> bool:
    """Walk every header and data block up to the end zero block; True when databases is in it."""
    found = False
    pending: str | None = None
    while True:
        block = _read_exact(stream, _TAR_BLOCK)
        if block == _ZERO_BLOCK:
            return found
        info = tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
        if info.type in _NAME_TYPES:
            pending = _long_name(info, _name_record(info, stream), pending)
            continue
        found = found or _is_databases_member(pending or info.name)
        pending = None
        if _has_payload(info):
            _skip_exact(stream, padded_size(info.size))


def verify_data_tar(partial: Path) -> None:
    """Read the whole tar.gz strictly and require a databases folder; anything less stops the upgrade."""
    try:
        with gzip.open(partial, "rb") as stream:
            found_databases = _walk_tar(stream)
            _skip_exact_to_end(stream)  # reads the gzip trailer: checks CRC and length
    except (tarfile.TarError, EOFError, OSError, zlib.error, ValueError) as exc:
        raise UpError("the backup is not readable") from exc
    if not found_databases:
        raise UpError("the backup is not readable: the data archive has no databases folder.")


def _skip_exact_to_end(stream: IO[bytes]) -> None:
    """Read the rest of the stream in bounded chunks."""
    while stream.read(_READ_CHUNK):
        pass


def _no_say(_line: str) -> None:
    """The default progress sink: say nothing."""


def write_verified_data_tar(
    target: ComposeTarget, image: str, folder: Path, run: Run, say: Callable[[str], None] = _no_say
) -> Path:
    """Write, read back and rename the data archive; returns the final tar.gz path."""
    partial_path = write_data_tar(target, image, folder, run)
    say("checking the backup...")
    verify_data_tar(partial_path)
    final = folder / _DATA_TAR
    try:
        with partial_path.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(partial_path, final)
    except OSError as exc:
        raise UpError(f"cannot finish {final}: {exc}") from exc
    return final


# --------------------------------------------------------------------------- copies


def _normalised(path: Path | str) -> str:
    """A comparable absolute path string."""
    return os.path.normcase(os.path.abspath(path))


def _is_within(path: Path, parent: Path) -> bool:
    """True when *path* is *parent* or lives below it."""
    try:
        return os.path.commonpath([_normalised(path), _normalised(parent)]) == _normalised(parent)
    except ValueError:
        return False


def _ignore_state_entry(src: str, names: list[str], *, exclude: str) -> set[str]:
    """Skip sockets and the backup folder itself when copying the state directory."""
    ignored: set[str] = set()
    for name in names:
        full = os.path.join(src, name)
        try:
            mode = os.lstat(full).st_mode
        except OSError:
            continue
        if stat.S_ISSOCK(mode) or _normalised(full) == exclude:
            ignored.add(name)
    return ignored


def copy_state_dir(state_dir: Path, folder: Path) -> None:
    """Copy the state directory into the backup as a plain tree, keeping symlinks as symlinks."""
    destination = folder / "state"
    if not state_dir.exists():
        return  # a checkout that never made a state directory has nothing to copy
    exclude = _normalised(folder)
    try:
        shutil.copytree(
            state_dir, destination, symlinks=True,
            ignore=partial(_ignore_state_entry, exclude=exclude),
        )
    except (OSError, shutil.Error) as exc:
        raise UpError(f"cannot copy {state_dir} into {destination}: {exc}") from exc


def copy_file_into(src: Path, folder: Path) -> None:
    """Copy one file into the backup folder, keeping its name and metadata."""
    try:
        shutil.copy2(src, folder / src.name)
    except (OSError, shutil.Error) as exc:
        raise UpError(f"cannot copy {src} into {folder}: {exc}") from exc


def copy_extras(compose_file: Path, env_file: Path | None, state_dir: Path, folder: Path) -> None:
    """Back up the compose file and a `.env` that lives outside the state directory."""
    copy_file_into(compose_file, folder)
    if env_file is None or not env_file.exists() or _is_within(env_file, state_dir):
        return
    copy_file_into(env_file, folder)


# --------------------------------------------------------------------------- backup


def make_backup(
    target: ComposeTarget,
    image: str,
    state_dir: Path,
    env_file: Path | None,
    run: Run,
    now: datetime,
    say: Callable[[str], None] = _no_say,
) -> Path:
    """Create the backup folder and fill it; nothing is deleted and errors name the folder."""
    folder = backup_folder_for(state_dir, now)
    create_backup_folder(folder)
    say("backing up the Neo4j data; this can take a while...")
    try:
        write_verified_data_tar(target, image, folder, run, say)
        copy_state_dir(state_dir, folder)
        copy_extras(target.compose_file, env_file, state_dir, folder)
    except (UpError, OSError, shutil.Error) as exc:
        raise UpError(f"the backup failed and was left at {folder}: {exc}") from exc
    return folder


# --------------------------------------------------------------------------- orchestration


@dataclass(frozen=True)
class UpgradeEnv:
    """Everything the guided upgrade touches, injected so tests need no docker, tty or clock."""

    state_dir: Path
    env_file: Path | None
    menhir_host: str
    menhir_port: int
    run: Run
    confirm: Callable[[str], bool]
    is_tty: Callable[[], bool]
    port_in_use: Callable[[str, int], bool]
    start: Callable[[], str]
    say: Callable[[str], None]
    now: Callable[[], datetime]
    disk_usage: Callable[[Path], _DiskUsage] = shutil.disk_usage
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class StartResult:
    """How a start ended: the `start` description, whether data was upgraded, and its backup."""

    description: str
    upgraded: bool
    backup: Path | None


#: One container as the user was shown it: id, running, started_at, exit code, version.
_ContainerMark = tuple[str, bool, str, int, tuple[int, int] | None]


@dataclass(frozen=True)
class _Snapshot:
    """The facts the user agreed to; a second reading must reproduce this exactly."""

    image: str
    data_kind: DataKind | None
    data_source: str | None
    has_data: bool
    proven_new: bool
    containers: tuple[_ContainerMark, ...]


_UNKNOWN_VERSION = "could not tell which Neo4j version made this data"
_MIN_VERSION_TEXT = f"{MIN_NEO4J_VERSION[0]}.{MIN_NEO4J_VERSION[1]}"
_CHANGED = "the situation changed while waiting; nothing was stopped, run again"
_CANCELLED = "cancelled: nothing was changed."
_DOCS_GOING_BACK = "docs/post-install.md, 'Going back to the old version'"


# --------------------------------------------------------------------------- guided start (U3)


def guided_start(compose_file: Path, env: UpgradeEnv) -> StartResult:
    """U2/U3: start the compose Neo4j service; existing data is upgraded only after a backup."""
    facts = gather(compose_file, env.run)
    decision = decide(facts)
    if decision is Decision.START:
        return StartResult(env.start(), False, None)
    if decision is Decision.START_AFTER_IMAGE_EDIT:
        return _start_after_image_edit(compose_file, facts.target.image, env)
    return _guided_upgrade(compose_file, facts, env)


def _start_after_image_edit(compose_file: Path, image: str, env: UpgradeEnv) -> StartResult:
    """U2: no data yet and an old image: change the image line and start, no question."""
    plan_image_edit(compose_file, image)
    apply_image_edit(compose_file, image)
    env.say(f"{compose_file}: the image line now reads {NEW_NEO4J_IMAGE}.")
    return StartResult(env.start(), False, None)


def _guided_upgrade(compose_file: Path, facts: DataFacts, env: UpgradeEnv) -> StartResult:
    """U3.1-8: refuse what must be refused, ask once, then stop, back up and start."""
    now = env.now()
    folder = backup_folder_for(env.state_dir, now)
    _preflight(compose_file, facts, env)
    _announce(facts, folder, env)
    _ask(env, folder)
    current = _reread_facts(compose_file, facts, env)
    original = _read_compose(compose_file)
    stopped: list[tuple[str, str]] = []
    try:
        _stop_and_backup(current, now, env, stopped)
        _prepare_start(compose_file, current, env)
    except BaseException as exc:
        _fail_before_start(exc, stopped, current.target, original, folder, env)
    description = _start_upgraded(folder, env)
    return StartResult(description, True, folder)


def _prepare_start(compose_file: Path, facts: DataFacts, env: UpgradeEnv) -> None:
    """U3.8: after the backup, check Menhir is still down, then change an old image line."""
    _require_free_port(env)
    if classify_image(facts.target.image) == "old":
        apply_image_edit(compose_file, facts.target.image)
    env.say(f"starting {reading_image(facts.target)}...")


def _require_writable_folder(compose_file: Path) -> None:
    """The edit needs a temp file next to the compose file; find out before anything is stopped."""
    try:
        fd, name = tempfile.mkstemp(prefix=f".{compose_file.name}.", suffix=".tmp", dir=compose_file.parent)
        os.close(fd)
        Path(name).unlink()
    except OSError as exc:
        raise UpError(f"cannot write in the folder of {compose_file}: {exc}") from exc


def _preflight(compose_file: Path, facts: DataFacts, env: UpgradeEnv) -> None:
    """U3.1-2: every refusal that must come before the question and before any stop."""
    if classify_image(facts.target.image) == "old":
        plan_image_edit(compose_file, facts.target.image)
        _require_writable_folder(compose_file)
    _require_terminal(env)
    _require_free_port(env)
    _require_clean_exits(facts.containers)
    _require_space(facts.target, env)


def _require_terminal(env: UpgradeEnv) -> None:
    """U3.1: the question needs a person at a terminal; there is no yes-flag."""
    if env.is_tty():
        return
    raise UpError(
        "this upgrade must be run in an interactive terminal so it can ask before converting "
        "the Neo4j data; there is no yes-flag. Stop Menhir and run the command again there."
    )


def _require_free_port(env: UpgradeEnv) -> None:
    """U3.1: Menhir, or a watchdog restarting it, still listens on its own host and port."""
    if not env.port_in_use(env.menhir_host, env.menhir_port):
        return
    raise UpError(
        f"Menhir is still answering on {env.menhir_host}:{env.menhir_port}; stop Menhir and any "
        "service or watchdog that restarts it, then run this command again."
    )


def _require_clean_exits(containers: tuple[ContainerInfo, ...]) -> None:
    """U3.1: a stopped last opener with a bad exit code must be started first."""
    for container in last_openers(containers):
        if container.running or container.exit_code in (0, 143):
            continue
        name = container.name or container.id
        raise UpError(
            f"the container {name} of this data did not shut down cleanly (exit code "
            f"{container.exit_code}); run `docker start {name}`, wait until it is up, then run "
            "this command again."
        )


def _require_space(target: ComposeTarget, env: UpgradeEnv) -> None:
    """U3.2: the backup of data plus state directory must fit on the disk."""
    data_kb = data_size_kb(target, reading_image(target), env.run)
    state_kb = tree_size_kb(env.state_dir)
    require_free_space(data_kb, state_kb, env.state_dir.parent, env.disk_usage)


def _announce(facts: DataFacts, folder: Path, env: UpgradeEnv) -> None:
    """U3.3: say what was found, that it cannot be undone and where the backup goes."""
    version = _describe_versions(facts.containers)
    env.say(f"found existing Neo4j data for {facts.target.compose_file}: {version}.")
    env.say(f"starting {reading_image(facts.target)} on it converts the data, and that cannot be undone.")
    env.say(f"the backup goes to {folder}; it holds all memories and keys.")
    env.say("Menhir must be stopped while the upgrade runs.")
    if version == _UNKNOWN_VERSION:
        env.say(
            f"if this data is already on Neo4j {_MIN_VERSION_TEXT}, "
            f"`docker compose -f {facts.target.compose_file} up -d --force-recreate neo4j` starts it without a backup."
        )


def _ask(env: UpgradeEnv, folder: Path) -> None:
    """U3.3: the one yes; anything else stops here with nothing changed."""
    question = (
        "back up the Neo4j data and upgrade it now? "
        f"The backup goes to {folder}, and the conversion cannot be undone."
    )
    if not env.confirm(question):
        raise UpError(_CANCELLED)


def _reread_facts(compose_file: Path, shown: DataFacts, env: UpgradeEnv) -> DataFacts:
    """U3.4: after the yes Menhir is still down and the facts are still the ones the user was shown."""
    _require_free_port(env)
    facts = gather(compose_file, env.run)
    if _snapshot(facts) != _snapshot(shown) or not _still_guided(facts):
        raise UpError(_CHANGED)
    return facts


def _still_guided(facts: DataFacts) -> bool:
    """True when a fresh decision still asks the user rather than starting or refusing."""
    try:
        return decide(facts) is Decision.GUIDED_UPGRADE
    except UpError as exc:
        raise UpError(_CHANGED) from exc


def _snapshot(facts: DataFacts) -> _Snapshot:
    """What a second reading of the same situation must reproduce exactly."""
    marks = sorted(
        (c.id, c.running, c.started_at, c.exit_code, c.version) for c in facts.containers
    )
    return _Snapshot(
        image=facts.target.image,
        data_kind=facts.target.data_kind,
        data_source=facts.target.data_source,
        has_data=facts.has_data,
        proven_new=facts.proven_new,
        containers=tuple(marks),
    )


def _stop_and_backup(
    facts: DataFacts, now: datetime, env: UpgradeEnv, stopped: list[tuple[str, str]]
) -> None:
    """U3.5-7: stop the old container, back up the data, prove it stayed stopped."""
    _stop_running(facts.containers, stopped, env)
    started = _require_stopped(facts.target, [cid for cid, _name in stopped], env)
    image = reading_image(facts.target)
    make_backup(facts.target, image, env.state_dir, env.env_file, env.run, now, say=env.say)
    _require_still_stopped(facts.target, started, env)


def _stop_running(
    containers: tuple[ContainerInfo, ...], stopped: list[tuple[str, str]], env: UpgradeEnv
) -> None:
    """U3.5: stop each running container of this data; its id and name are recorded before the stop."""
    running = [container for container in containers if container.running]
    if running:
        env.say("stopping the Neo4j container; this can take up to two minutes...")
    for container in running:
        stopped.append((container.id, container.name or container.id))
        _docker(env.run, ["docker", "stop", "-t", "120", container.id])


def _require_stopped(
    target: ComposeTarget, attempted_ids: list[str], env: UpgradeEnv
) -> dict[str, str]:
    """U3.5: inspect again: nothing runs and the last openers exited cleanly; {id: started_at}."""
    containers = find_containers(target, env.run)
    for container in containers:
        _require_container_down(container)
    for container in _exit_checked(containers, attempted_ids):
        _require_clean_exit(container)
    return {container.id: container.started_at for container in containers}


def _exit_checked(
    containers: tuple[ContainerInfo, ...], attempted_ids: list[str]
) -> tuple[ContainerInfo, ...]:
    """U3.5: whose exit code matters now: the last openers and the containers this run stopped."""
    opener_ids = {container.id for container in last_openers(containers)}
    return tuple(
        container
        for container in containers
        if container.ran and (container.id in opener_ids or container.id in attempted_ids)
    )


def _require_container_down(container: ContainerInfo) -> None:
    """Stop unless the container is down."""
    if not container.running:
        return
    name = container.name or container.id
    raise UpError(f"the container {name} is still running after docker stop; nothing was backed up.")


def _require_clean_exit(container: ContainerInfo) -> None:
    """Stop unless the container exited with 0 or 143."""
    if container.exit_code in (0, 143):
        return
    name = container.name or container.id
    raise UpError(
        f"the container {name} exited with code {container.exit_code} instead of 0 or 143; "
        f"nothing was backed up. Run `docker start {name}`, wait until it is up, then run this "
        "command again."
    )


def _require_still_stopped(target: ComposeTarget, started: dict[str, str], env: UpgradeEnv) -> None:
    """U3.7: a container that came back during the copy makes the backup untrustworthy."""
    for container in find_containers(target, env.run):
        if not container.running and started.get(container.id) == container.started_at:
            continue
        name = container.name or container.id
        raise UpError(
            f"the container {name} was started again while the backup ran, so the backup cannot "
            "be trusted; stop it and run this command again."
        )


def _start_upgraded(folder: Path, env: UpgradeEnv) -> str:
    """U3.8: the point of no return: start the new version. The old container is never restarted."""
    try:
        return env.start()
    except BaseException as exc:
        note = _after_stop_note(folder)
        if isinstance(exc, UpError):
            raise UpError(f"{exc}; {note}") from exc
        env.say(note)
        raise


def _after_stop_note(folder: Path) -> str:
    """U3.9: what to say when it fails after the old container was stopped."""
    return (
        f"the backup is in {folder}; to go back to the old Neo4j version see {_DOCS_GOING_BACK}; "
        "running the same command again is safe."
    )


def _fail_before_start(
    exc: BaseException,
    stopped: list[tuple[str, str]],
    target: ComposeTarget,
    original: bytes,
    folder: Path,
    env: UpgradeEnv,
) -> NoReturn:
    """U3.9: a failure or Ctrl-C before `env.start()`: bring the old Neo4j back, say so, re-raise."""
    status, second = _restore(stopped, target, original, env)
    text = f"{status}; the data was not converted{_partial_note(folder)}"
    if second is None and isinstance(exc, UpError):
        raise UpError(f"{exc}; {text}") from exc
    env.say(f"the upgrade was stopped: {text}.")
    if second is not None:
        raise second from exc
    raise exc


def _restore(
    stopped: list[tuple[str, str]], target: ComposeTarget, original: bytes, env: UpgradeEnv
) -> tuple[str, BaseException | None]:
    """The restart status, and the second interruption when the restart itself was interrupted."""
    try:
        # First: a compose file left on the new image would convert the data on the next plain `up`.
        warning = _undo_image_edit(target, original)
        return warning + _restart_status(stopped, target, env), None
    except BaseException as second:
        names = " ".join(name for _cid, name in stopped)
        return f"Neo4j may still be stopped (the restart was interrupted); run `docker start {names}`", second


def _restart_status(stopped: list[tuple[str, str]], target: ComposeTarget, env: UpgradeEnv) -> str:
    """U3.9: restart every container this run asked to stop, and say what was observed."""
    if not stopped:
        return "no container had been stopped"
    skip = {cid for cid, _name in stopped}
    problems = {name: _restart_one(cid, target, skip, env) for cid, name in stopped}
    back = [name for name, problem in problems.items() if problem is None]
    parts = [f"the stopped Neo4j container {', '.join(back)} was started again"] if back else []
    for name, problem in problems.items():
        if problem is not None:
            parts.append(f"Neo4j is stopped ({problem}); run `docker start {name}` when it is safe")
    return "; ".join(parts)


def _restart_one(cid: str, target: ComposeTarget, skip: set[str], env: UpgradeEnv) -> str | None:
    """Stop (so an interrupted stop finishes), then start and watch; None when it is running."""
    _try_docker(env.run, ["docker", "stop", "-t", "120", cid])
    blocker = _other_running(target, skip, env)
    if blocker:
        return f"{blocker} is running on the same data"
    _try_docker(env.run, ["docker", "start", cid])
    return None if _observe_running(cid, env) else "it did not start"


def _other_running(target: ComposeTarget, skip: set[str], env: UpgradeEnv) -> str:
    """The name of another running container that uses this data, or an empty string."""
    try:
        found = find_containers(target, env.run)
    except Exception:
        return ""
    return next((c.name or c.id for c in found if c.running and c.id not in skip), "")


def _observe_running(cid: str, env: UpgradeEnv) -> bool:
    """True when `docker inspect` shows the container running, after a few short polls."""
    for poll in range(_RESTART_POLLS):
        if _is_running_now(cid, env):
            return True
        if poll < _RESTART_POLLS - 1:
            env.sleep(_RESTART_POLL_SECONDS)
    return False


def _is_running_now(cid: str, env: UpgradeEnv) -> bool:
    """`State.Running` of one container as docker reports it now; any trouble means no."""
    try:
        result = _docker_run(env.run, ["docker", "inspect", cid])
        entries = json.loads(result.stdout) if result.returncode == 0 else []
        return bool(_map_of(_map_of(entries[0]).get("State")).get("Running")) if entries else False
    except Exception:
        return False


def _try_docker(run: Run, argv: list[str]) -> bool:
    """Run a docker command and report whether it worked; a failure is never raised."""
    try:
        return _docker_run(run, argv).returncode == 0
    except Exception:
        return False


def _partial_note(folder: Path) -> str:
    """Name the backup folder as a partial backup only when this run created it."""
    return f"; partial backup left at {folder}" if folder.exists() else ""


def _describe_versions(containers: tuple[ContainerInfo, ...]) -> str:
    """The Neo4j versions of the last openers, or that we could not tell."""
    versions = sorted(
        {c.version for c in last_openers(containers) if c.version is not None}
    )
    if not versions:
        return _UNKNOWN_VERSION
    return ", ".join(f"Neo4j {major}.{minor}" for major, minor in versions)


# --------------------------------------------------------------------------- --check (U5)


def check_report(compose_file: Path, run: Run) -> str | None:
    """U5 --check: read-only. One sentence when a real run would ask and back up first."""
    try:
        return _check_body(compose_file, run)
    except _Refusal as exc:
        return f"the real run `menhir up --compose-neo4j` would stop: {exc}"


def _check_body(compose_file: Path, run: Run) -> str | None:
    """What the real run would do for this compose file: None when it just starts."""
    target = read_target(compose_file, run)
    if target.data_kind is None or not _data_source_exists(target, run):
        return None
    containers = find_containers(target, run)
    if is_proven_new(containers):
        _refuse_old_image(target)
        return None
    return _check_sentence(target, containers)


def _check_sentence(target: ComposeTarget, containers: tuple[ContainerInfo, ...]) -> str:
    """U5 --check: what the real run would do with this data, and which data it is."""
    return (
        f"data from an older or unknown Neo4j was found in {target.data_kind} {target.data_source} "
        f"({_describe_versions(containers)}); the real run `menhir up --compose-neo4j` would ask "
        "and back it up first."
    )


__all__ = [
    "DOCS_MOVING_FROM_5",
    "NEW_NEO4J_IMAGE",
    "ComposeTarget",
    "ContainerInfo",
    "DataFacts",
    "DataKind",
    "Decision",
    "ImageClass",
    "Run",
    "StartResult",
    "UpgradeEnv",
    "VolumeCheck",
    "apply_image_edit",
    "backup_folder_for",
    "check_report",
    "classify_image",
    "copy_extras",
    "copy_file_into",
    "copy_state_dir",
    "create_backup_folder",
    "data_size_kb",
    "decide",
    "ensure_image",
    "find_containers",
    "gather",
    "guided_start",
    "has_data",
    "is_proven_new",
    "last_openers",
    "make_backup",
    "plan_image_edit",
    "read_target",
    "reading_image",
    "require_free_space",
    "tree_size_kb",
    "verify_data_tar",
    "volume_exists",
    "write_data_tar",
    "write_verified_data_tar",
]
