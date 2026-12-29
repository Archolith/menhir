"""Start the compose Neo4j service, and upgrade Neo4j 5 data only after a yes and a verified backup.

Read the facts, decide, then ask, stop, back up, change the image and start. Every docker call goes
through the injected ``run`` with an argument list only. Anything that must stop is an `UpError`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Literal, Protocol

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
_LABEL_SERVICE = "com.docker.compose.service"
_LABEL_PROJECT = "com.docker.compose.project"
_DATA_PROBE = "test -d /data/databases -o -d /data/transactions"
# A tag starts with `<major>` and optionally `.<minor>`, then a separator or nothing.
_TAG_NUMBERS = re.compile(r"^(\d+)(?:\.(\d+))?(?:[.+-]|$)")
_TARBALL_NUMBERS = re.compile(r"neo4j-(?:community|enterprise)-(\d+)\.(\d+)")

_DATA_TAR = "neo4j-data.tar.gz"
_DATA_TAR_PARTIAL = "neo4j-data.tar.gz.partial"
_READ_CHUNK = 1024 * 1024
_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_IMAGE_LINE = re.compile(r"""^\s*image:\s*["']?neo4j:5[^\s"']*["']?\s*(?:#.*)?$""")
_IMAGE_PARTS = re.compile(
    r"""^(?P<prefix>\s*image:\s*)(?P<quote>["']?)(?P<value>neo4j:5[^\s"']*)(?P=quote)(?P<suffix>\s*(?:#.*)?)$"""
)
_OLD_COMMUNITY = re.compile(r"^neo4j:5(?:-community|\.\d+\.\d+(?:-community)?)$")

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
    """One container that mounts the target's data at /data (or the service's own one)."""

    id: str
    name: str
    running: bool
    exit_code: int
    started_at: str
    version: tuple[int, int] | None  # from NEO4J_TARBALL; None when unreadable
    is_own: bool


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
    minor = int(numbers.group(2) or 0)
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
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise UpError(f"looking for a database in /data failed: {_last_line(result)}")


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

    Without a /data mount in the compose file only the service's own containers are kept, so
    the caller can still see that one exists.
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
    if not _is_relevant(entry, target, own):
        return None
    state = _map_of(entry.get("State"))
    return ContainerInfo(
        id=str(entry.get("Id") or ""),
        name=_container_name(entry),
        running=bool(state.get("Running", False)),
        exit_code=_as_int(state.get("ExitCode")),
        started_at=str(state.get("StartedAt") or _ZERO_TIME),
        version=_tarball_version(config.get("Env")),
        is_own=own,
    )


def _is_relevant(entry: dict[str, object], target: ComposeTarget, own: bool) -> bool:
    """The mount decides; without a /data mount only the service's own containers matter."""
    if target.data_kind is None:
        return own
    return _uses_data(entry, target)


def _uses_data(entry: dict[str, object], target: ComposeTarget) -> bool:
    """True when one of the container's mounts maps the target's data onto /data."""
    mounts = entry.get("Mounts")
    if not isinstance(mounts, list):
        return False
    return any(_mount_matches(mount, target) for mount in mounts if isinstance(mount, dict))


def _mount_matches(mount: dict[str, object], target: ComposeTarget) -> bool:
    """True when this one mount is the target's data at /data."""
    if target.data_kind is None or not target.data_source:
        return False
    if _container_path(mount.get("Destination")) != _DATA_TARGET:
        return False
    if target.data_kind == "volume":
        return _mount_field(mount, "Name") == target.data_source
    return _normalise_path(_mount_field(mount, "Source")) == _normalise_path(target.data_source)


def _mount_field(mount: dict[str, object], key: str) -> str:
    value = mount.get(key)
    return value if isinstance(value, str) else ""


def _normalise_path(value: object) -> str:
    """A host path for comparison: forward slashes, no trailing slash, case-folded per OS."""
    return os.path.normcase(str(value or "").replace("\\", "/").rstrip("/"))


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


def is_proven_new(containers: tuple[ContainerInfo, ...]) -> bool:
    """U1.4: durable proof that 2026.11+ already opened this data (started, version readable)."""
    return any(
        container.version is not None
        and container.version >= MIN_NEO4J_VERSION
        and container.started_at not in ("", _ZERO_TIME)
        for container in containers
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
        if container.running and not container.is_own:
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
    raise UpError(
        f"the data in {target.data_source} was already opened by Neo4j 2026.11 or newer, but "
        f"{target.compose_file} still starts {target.image or 'no image'}; set the image to "
        f"{NEW_NEO4J_IMAGE} ({DOCS_MOVING_FROM_5})."
    )


# --------------------------------------------------------------------------- U4: compose image edit


def _read_compose_lines(compose_file: Path) -> list[str]:
    """The compose file as text lines, line endings kept."""
    try:
        return compose_file.read_bytes().decode("utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError) as exc:
        raise UpError(f"cannot read {compose_file}: {exc}") from exc


def _split_ending(line: str) -> tuple[str, str]:
    """Split one line into its body and its original line ending."""
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _image_line(lines: list[str], compose_file: Path) -> tuple[int, re.Match[str]]:
    """Find the one plain Neo4j 5 Community image line; anything else stops the edit."""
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
    if parts is None or _OLD_COMMUNITY.fullmatch(parts.group("value")) is None:
        raise UpError(
            f"{compose_file} line {index + 1} is not a plain Neo4j 5 Community image "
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


def plan_image_edit(compose_file: Path) -> None:
    """U4: stop unless exactly one Neo4j 5 Community image line can be updated."""
    _image_line(_read_compose_lines(compose_file), compose_file)


def apply_image_edit(compose_file: Path) -> None:
    """U4: replace just the image value with `NEW_NEO4J_IMAGE`, keeping the rest of the line."""
    lines = _read_compose_lines(compose_file)
    index, parts = _image_line(lines, compose_file)
    _body, ending = _split_ending(lines[index])
    quote = parts.group("quote")
    lines[index] = f"{parts.group('prefix')}{quote}{NEW_NEO4J_IMAGE}{quote}{parts.group('suffix')}{ending}"
    _replace_file(compose_file, "".join(lines).encode("utf-8"))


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
        "docker", "run", "--rm", "-v", f"{source}:{_DATA_TARGET}:ro",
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


def _drain_regular(archive: tarfile.TarFile, member: tarfile.TarInfo) -> None:
    """Read a regular member to the end in bounded chunks."""
    handle = archive.extractfile(member)
    if handle is None:
        return
    with handle:
        while handle.read(_READ_CHUNK):
            pass


def verify_data_tar(partial: Path) -> None:
    """Read the whole tar.gz and require a databases folder; unreadable archives stop the upgrade."""
    found_databases = False
    try:
        with tarfile.open(partial, "r|gz") as archive:
            for member in archive:
                if _is_databases_member(member.name):
                    found_databases = True
                if member.isreg():
                    _drain_regular(archive, member)
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise UpError("the backup is not readable") from exc
    if not found_databases:
        raise UpError("the backup is not readable: the data archive has no databases folder.")


def write_verified_data_tar(target: ComposeTarget, image: str, folder: Path, run: Run) -> Path:
    """Write, read back and rename the data archive; returns the final tar.gz path."""
    partial_path = write_data_tar(target, image, folder, run)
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
) -> Path:
    """Create the backup folder and fill it; nothing is deleted and errors name the folder."""
    folder = backup_folder_for(state_dir, now)
    create_backup_folder(folder)
    try:
        write_verified_data_tar(target, image, folder, run)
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
        return _start_after_image_edit(compose_file, env)
    return _guided_upgrade(compose_file, facts, env)


def _start_after_image_edit(compose_file: Path, env: UpgradeEnv) -> StartResult:
    """U2: no data yet and an old image: change the image line and start, no question."""
    plan_image_edit(compose_file)
    apply_image_edit(compose_file)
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
    _stop_and_backup(current, folder, now, env)
    description = _start_upgraded(compose_file, current, folder, env)
    return StartResult(description, True, folder)


def _preflight(compose_file: Path, facts: DataFacts, env: UpgradeEnv) -> None:
    """U3.1-2: every refusal that must come before the question and before any stop."""
    if classify_image(facts.target.image) == "old":
        plan_image_edit(compose_file)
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
    """U3.1: a stopped container of this data with a bad exit code must be started first."""
    for container in containers:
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
    env.say(f"starting Neo4j {NEW_NEO4J_IMAGE} on it converts the data, and that cannot be undone.")
    env.say(f"the backup goes to {folder}; it holds all memories and keys.")
    env.say("Menhir must be stopped while the upgrade runs.")
    if version == _UNKNOWN_VERSION:
        env.say(
            f"if this data is already on Neo4j {_MIN_VERSION_TEXT}, "
            f"`docker compose -f {facts.target.compose_file} up -d neo4j` starts it without a backup."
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
    """U3.4: after the yes the facts must still be the ones the user was shown."""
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


def _stop_and_backup(facts: DataFacts, folder: Path, now: datetime, env: UpgradeEnv) -> None:
    """U3.5-7: stop the old container, back up the data, prove it stayed stopped."""
    attempted: list[str] = []
    try:
        _stop_running(facts.containers, attempted, env)
        started = _require_stopped(facts.target, env)
        image = reading_image(facts.target)
        make_backup(facts.target, image, env.state_dir, env.env_file, env.run, now)
        _require_still_stopped(facts.target, started, env)
    except BaseException as exc:
        status = _restart_status(attempted, env)
        note = _partial_note(folder)
        if isinstance(exc, UpError):
            raise UpError(f"{exc}; {status}{note}") from exc
        env.say(f"the upgrade was stopped: {status}{note}.")
        raise


def _stop_running(containers: tuple[ContainerInfo, ...], attempted: list[str], env: UpgradeEnv) -> None:
    """U3.5: stop each running container of this data; its id is recorded before the stop."""
    for container in containers:
        if not container.running:
            continue
        attempted.append(container.id)
        _docker(env.run, ["docker", "stop", "-t", "120", container.id])


def _require_stopped(target: ComposeTarget, env: UpgradeEnv) -> dict[str, str]:
    """U3.5: inspect again: nothing runs, each exit code is 0 or 143; returns {id: started_at}."""
    started: dict[str, str] = {}
    for container in find_containers(target, env.run):
        _require_container_down(container)
        started[container.id] = container.started_at
    return started


def _require_container_down(container: ContainerInfo) -> None:
    """Stop unless the container is down and its exit code is 0 or 143."""
    name = container.name or container.id
    if container.running:
        raise UpError(f"the container {name} is still running after docker stop; nothing was backed up.")
    if container.exit_code not in (0, 143):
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


def _start_upgraded(compose_file: Path, facts: DataFacts, folder: Path, env: UpgradeEnv) -> str:
    """U3.8: change an old image line, then start. The old container is never restarted."""
    try:
        if classify_image(facts.target.image) == "old":
            apply_image_edit(compose_file)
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


def _restart_status(attempted: list[str], env: UpgradeEnv) -> str:
    """U3.9: start every container this run stopped, and say how that went."""
    if not attempted:
        return "no container had been stopped"
    failed = [cid for cid in attempted if not _try_docker(env.run, ["docker", "start", cid])]
    if not failed:
        return "the stopped Neo4j container was started again"
    return f"could not start {', '.join(failed)} again (run `docker start {failed[0]}`)"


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
    """The Neo4j versions that opened this data, or that we could not tell."""
    versions = sorted({container.version for container in containers if container.version is not None})
    if not versions:
        return _UNKNOWN_VERSION
    return ", ".join(f"Neo4j {major}.{minor}" for major, minor in versions)


# --------------------------------------------------------------------------- --check (U5)


def check_report(compose_file: Path, run: Run) -> str | None:
    """U5 --check: read-only. One sentence when a real run would ask and back up first."""
    target = read_target(compose_file, run)
    if target.data_kind is None or not _data_source_exists(target, run):
        return None
    containers = find_containers(target, run)
    if is_proven_new(containers):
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
