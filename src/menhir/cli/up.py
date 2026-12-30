"""`menhir up`: one command from a fresh checkout to a running server.

Composes steps that already exist -- `setup` (env), the root compose file (Neo4j), preflight
(`check`), and `serve` -- and adds only what sat between them: a bounded wait for Bolt after
`docker compose up`, and a tier report that names the `.env` key behind each missing
capability instead of a stack trace.
"""

from __future__ import annotations

import io
import logging
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlparse

import typer

from menhir.cli.setup import SetupError, apply_setup, find_home
from menhir.cli.up_error import UpError

if TYPE_CHECKING:
    from menhir.cli.neo4j_upgrade import StartResult

DEFAULT_WAIT_TIMEOUT_S = 60.0
_UPGRADE_WAIT_TIMEOUT_S = 600.0
_POLL_INTERVAL_S = 2.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_PROBE_HOSTS = {"0.0.0.0": "127.0.0.1", "::": "127.0.0.1"}


def neo4j_is_loopback(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def ensure_compose_file(repo: Path) -> Path:
    """The compose file in *repo*, writing the bundled one when it is missing."""

    compose_file = repo / "docker-compose.yml"
    if compose_file.is_file():
        return compose_file
    # Outside a checkout there is no repository compose file, so write the bundled one
    # into the same directory `.env` lives in. Its credentials are COMPOSE_NEO4J_KEYS,
    # which setup has already written to `.env`.
    from menhir.cli.setup import _GENERATED_COMPOSE

    try:
        compose_file.write_text(_GENERATED_COMPOSE, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise UpError(f"--compose-neo4j needs {compose_file}, which could not be written: {exc}") from exc
    return compose_file


def _never_started(compose: list[str], run: Callable[..., subprocess.CompletedProcess[str]]) -> bool:
    """True when the Neo4j container was created but could not start, for example on a taken port.

    Docker leaves such a container without a network and compose reuses it, so Neo4j would stop
    seconds after the next start. Neo4j never ran in it, so replacing it loses nothing.
    """
    listed = run(
        [*compose, "ps", "-a", "--status", "created", "-q", "neo4j"],
        text=True,
        capture_output=True,
        check=False,
    )
    return listed.returncode == 0 and bool((listed.stdout or "").strip())


def compose_neo4j_up(repo: Path, *, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> str:
    """Start the root compose file's Neo4j service. Returns a one-line description."""

    compose_file = ensure_compose_file(repo)
    compose = ["docker", "compose", "-f", str(compose_file)]
    try:
        recreate = ["--force-recreate"] if _never_started(compose, run) else []
        result = run(
            [*compose, "up", "-d", *recreate, "neo4j"],
            text=True,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise UpError("docker is not on PATH; install Docker or point NEO4J_URI at an existing Neo4j.") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise UpError("docker compose up failed: " + (detail[-1] if detail else f"exit {result.returncode}"))
    return f"docker compose up -d neo4j ({compose_file})"


def _serve_bind(host: str | None, port: int | None) -> tuple[str, int]:
    """The host and port `serve` would bind: the passed values, else the configured defaults."""
    from menhir.config import MemorySettings

    settings = MemorySettings.from_env()
    return host or settings.api_host, port or settings.api_port


def _port_in_use(host: str, port: int) -> bool:
    """True when a connection to *host*:*port* is accepted; a wildcard bind is probed on loopback."""
    target = _PROBE_HOSTS.get(host, host)
    family = socket.AF_INET6 if ":" in target else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((target, port)) == 0


def start_compose_neo4j(checkout: Path, *, host: str | None, port: int | None) -> StartResult:
    """Start compose Neo4j through the guided upgrade flow and return its result."""
    from menhir.cli.neo4j_upgrade import UpgradeEnv, guided_start
    from menhir.config.graph_backend_config import resolve_env_file
    from menhir.infrastructure.paths import state_dir

    compose_file = ensure_compose_file(checkout)
    menhir_host, menhir_port = _serve_bind(host, port)
    env = UpgradeEnv(
        state_dir=state_dir(),
        env_file=resolve_env_file(checkout),
        menhir_host=menhir_host,
        menhir_port=menhir_port,
        run=subprocess.run,
        confirm=lambda question: typer.confirm(question, default=False),
        is_tty=sys.stdin.isatty,
        port_in_use=_port_in_use,
        start=lambda: compose_neo4j_up(checkout),
        say=typer.echo,
        now=lambda: datetime.now(timezone.utc),
    )
    return guided_start(compose_file, env)


def _check_upgrade_needed(checkout: Path) -> bool:
    """--check: one read-only docker check; echo a sentence and return True when an upgrade waits."""
    compose_file = checkout / "docker-compose.yml"
    if not compose_file.is_file():
        return False
    from menhir.cli.neo4j_upgrade import check_report

    try:
        sentence = check_report(compose_file, subprocess.run)
    except UpError:
        return False  # docker missing or unavailable: keep today's --check output
    if sentence is None:
        return False
    typer.echo(f"[neo4j] {sentence}")
    return True


def wait_for_neo4j(
    *,
    uri: str,
    user: str,
    password: str,
    timeout_s: float,
    probe: Callable[[str, str, str], str],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Poll Neo4j until it answers, refuses the credentials, or ``timeout_s`` elapses.

    Returns the last probe outcome (``ok`` / ``unauthorized`` / ``unsupported_version`` /
    ``unreachable``). A refused
    password ends the wait at once: no amount of waiting makes it right. The first probe is
    immediate.
    """

    deadline = clock() + max(0.0, timeout_s)
    while True:
        status = probe(uri, user, password)
        if status != "unreachable":
            return status
        if clock() >= deadline:
            return status
        sleep(_POLL_INTERVAL_S)


@dataclass(frozen=True)
class TierLine:
    capability: str
    ready: bool
    hint: str  # the .env keys (or action) that turn this on; empty when ready

    def render(self) -> str:
        mark = "ok  " if self.ready else "MISS"
        return f"[{mark}] {self.capability}" + (f"  <- {self.hint}" if self.hint and not self.ready else "")


def _effective_graph_backend(settings: object) -> str:
    """Return the configured graph backend name ('falkor' or 'neo4j')."""
    from menhir.infrastructure.graph_backend import selected_graph_backend

    return selected_graph_backend(settings)


def tier_report(capabilities: object, settings: object, *, falkor_problem: str | None = None) -> list[TierLine]:
    """Map a RuntimeCapabilities snapshot to lines that say what to set.

    *falkor_problem*, when given, replaces the generic pip/writable hint on the falkor row with
    the concrete reason the real store location (or the copy of it) could not be used.
    """

    from menhir.infrastructure.providers import ProviderConfig, ProviderKind

    llm = ProviderConfig.for_graphiti_llm(settings)  # type: ignore[arg-type]
    embed = ProviderConfig.for_graphiti_embedder(settings)  # type: ignore[arg-type]

    credential = str(getattr(capabilities, "cloud_credential", "n/a"))
    cloud_note = {
        "verified": " (openai: key verified via GET /v1/models)",
        "rejected": " (openai: key REJECTED)",
        "missing": " (openai: OPENAI_API_KEY is empty)",
        "unverified": " (openai: key present; could not reach api.openai.com to verify)",
    }.get(credential, "")
    if llm.kind is ProviderKind.OPENAI and credential == "missing":
        llm_hint = "OPENAI_API_KEY is empty -- set it"
    elif llm.kind is ProviderKind.OPENAI and credential == "rejected":
        llm_hint = "OPENAI_API_KEY was rejected with 401/403 -- set a valid key"
    elif llm.kind is ProviderKind.OPENAI:
        llm_hint = "OPENAI_API_KEY, OPENAI_CHAT_MODEL"
    elif llm.kind is ProviderKind.LOCAL:
        llm_hint = "LOCAL_LLM_BASE_URL must answer GET /v1/models and list LOCAL_LLM_CHAT_MODEL"
    else:
        llm_hint = "GRAPHITI_LLM_PROVIDER must be local or openai"
    if embed.kind is ProviderKind.OPENAI and credential == "missing":
        embed_hint = "OPENAI_API_KEY is empty -- set it"
    elif embed.kind is ProviderKind.OPENAI and credential == "rejected":
        embed_hint = "OPENAI_API_KEY was rejected with 401/403 -- set a valid key"
    elif embed.kind is ProviderKind.OPENAI:
        embed_hint = "OPENAI_API_KEY, OPENAI_EMBED_MODEL"
    elif embed.kind is ProviderKind.LOCAL:
        embed_hint = "the embedding server must be running and list LOCAL_LLM_EMBED_MODEL at GET /v1/models (LOCAL_LLM_EMBED_BASE_URL if separate)"
    else:
        embed_hint = "GRAPHITI_EMBED_PROVIDER must be local or openai"

    backend = _effective_graph_backend(settings)
    graph_line = (
        TierLine(
            "falkor: embedded store ready",
            bool(getattr(capabilities, "neo4j_ready", False)),
            falkor_problem
            or 'pip install "archolith-menhir[falkor]" and verify MENHIR_FALKOR_PATH is writable',
        )
        if backend == "falkor"
        else TierLine(
            "neo4j: reachable",
            bool(getattr(capabilities, "neo4j_ready", False)),
            "NEO4J_USER / NEO4J_PASSWORD were rejected by the server -- fix the credentials"
            if getattr(capabilities, "neo4j_status", "") == "unauthorized"
            else "Neo4j is not 2026.11 or newer -- upgrade it (docs/post-install.md, 'Moving from Neo4j 5')"
            if getattr(capabilities, "neo4j_status", "") == "unsupported_version"
            else "NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD (or `menhir up --compose-neo4j`)",
        )
    )

    lines = [
        TierLine("python: graphiti_core importable", bool(getattr(capabilities, "graphiti_dependency_ready", False)),
                 "pip install . (or -e .) into the interpreter running menhir"),
        TierLine("python: interpreter guard", bool(getattr(capabilities, "venv_ready", True)),
                 "run from the checkout .venv, or set MENHIR_ALLOW_SYSTEM_PYTHON=1"),
        graph_line,
        TierLine(
            "llm: graphiti extraction" + (cloud_note if llm.kind is ProviderKind.OPENAI else ""),
            bool(getattr(capabilities, "graphiti_llm_ready", False)),
            llm_hint,
        ),
        TierLine(
            "llm: embeddings"
            + (cloud_note if embed.kind is ProviderKind.OPENAI else "")
            + _unlisted_note(capabilities, embed.embed_model),
            bool(getattr(capabilities, "embedder_ready", False)),
            embed_hint,
        ),
    ]
    return lines


def _unlisted_note(capabilities: object, embed_model: str) -> str:
    """Annotate the embeddings row when the endpoint did not list the model it will serve.

    Without this the report says `[ok] llm: embeddings` while the startup log says the model
    is absent from GET /models -- two health signals about one thing, apparently disagreeing.
    A cold-start evaluator had to read the log carefully to decide it was not a real failure.
    """

    unlisted = tuple(getattr(capabilities, "unlisted_models", ()) or ())
    if embed_model and embed_model in unlisted:
        return " (not listed at /models; gateways often omit models they serve -- verified on first call)"
    return ""


def render_report(lines: list[TierLine], startup_mode: str, *, backend: str = "neo4j") -> str:
    body = "\n".join(line.render() for line in lines)
    unavailable_msg = (
        "startup mode: unavailable -- embedded FalkorDBLite store is required to start."
        if backend == "falkor"
        else "startup mode: unavailable -- Neo4j is required to start."
    )
    tail = {
        "full": "startup mode: full -- reads, writes, and enrichment.",
        "degraded_reads_only": "startup mode: degraded_reads_only -- recall works; new memories queue until the LLM is reachable.",
        "degraded_queue_only": "startup mode: degraded_queue_only -- writes queue; recall needs the embedder.",
        "unavailable": unavailable_msg,
    }.get(startup_mode, f"startup mode: {startup_mode}")
    return f"{body}\n{tail}"


def cannot_start(capabilities: object) -> bool:
    """Neo4j unreachable or the interpreter guard failed: no server at all."""

    return not getattr(capabilities, "neo4j_ready", False) or not getattr(capabilities, "venv_ready", True)


def cannot_enrich(capabilities: object) -> bool:
    """The chosen provider's extraction or embedding row is a MISS.

    The server would start, but new memories would never be enriched (or recall would have no
    embedder), so `menhir up` stops instead of serving unless --allow-degraded is passed.
    """

    return not getattr(capabilities, "graphiti_llm_ready", False) or not getattr(capabilities, "embedder_ready", False)


def report_readiness(checkout: Path) -> tuple[object, bool]:
    """Load the checkout's .env, run preflight, print the tier report.

    Returns ``(capabilities, blocking)`` where ``blocking`` means `menhir up` would refuse to
    serve: Neo4j unreachable, the interpreter guard failed, or the extraction or embedding
    provider is not ready. Shared by ``menhir up`` and the end of
    ``menhir setup`` so a newcomer sees the same picture -- and the same next command -- from
    either entry point.
    """

    import os

    from dotenv import load_dotenv

    from menhir.config.graph_backend_config import resolve_env_file

    resolved_env = resolve_env_file(checkout).resolve()
    prior_env_file = os.environ.get("ENV_FILE")
    os.environ["ENV_FILE"] = str(resolved_env)
    try:
        load_dotenv(resolved_env, override=False)

        from menhir.config import MemorySettings
        from menhir.core import collect_runtime_capabilities

        settings = MemorySettings.from_env()
        backend = _effective_graph_backend(settings)
        capabilities = collect_runtime_capabilities(settings)
        typer.echo(render_report(tier_report(capabilities, settings), capabilities.startup_mode, backend=backend))
        blocking = cannot_start(capabilities) or cannot_enrich(capabilities)
        return capabilities, blocking
    finally:
        if prior_env_file is None:
            os.environ.pop("ENV_FILE", None)
        else:
            os.environ["ENV_FILE"] = prior_env_file


def next_step_hint(blocking: bool, *, backend: str = "neo4j", command: str = "menhir up") -> str:
    if blocking:
        return f"Next: fix the MISS lines above, then run '{command}' to start the server."
    if backend == "falkor":
        return (
            f"Next: run '{command}' to start the server "
            "(point CLI hooks and MCP clients at MENHIR_BACKEND_URL so they share the embedded runtime)."
        )
    compose_suffix = "" if "--compose-neo4j" in command else " (add --compose-neo4j for the bundled Neo4j)"
    return f"Next: run '{command}' to start the server{compose_suffix}."


def _format_seconds(value: float) -> str:
    """Print a whole number of seconds without a trailing ``.0`` (``30.0`` -> ``30``)."""

    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _quoted_option(name: str, value: str) -> str:
    """An option carrying *value*, double-quoted when the value contains a space."""

    return f'{name} "{value}"' if " " in value else f"{name} {value}"


def _up_command(
    provider: str | None,
    compose_neo4j: bool,
    *,
    repo: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    allow_degraded: bool = False,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
) -> str:
    """Rebuild the `menhir up` command from the options --check planned but did not save.

    Only options the user set away from their default are carried, so the hint stays short
    while reproducing the run they asked for.
    """

    parts = ["menhir up"]
    if provider:
        parts.append(f"--provider {provider}")
    if compose_neo4j:
        parts.append("--compose-neo4j")
    if repo is not None:
        parts.append(_quoted_option("--repo", str(repo)))
    if host is not None:
        parts.append(f"--host {host}")
    if port is not None:
        parts.append(f"--port {port}")
    if allow_degraded:
        parts.append("--allow-degraded")
    if wait_timeout != DEFAULT_WAIT_TIMEOUT_S:
        parts.append(f"--wait-timeout {_format_seconds(wait_timeout)}")
    return " ".join(parts)


def _compose_write_line(checkout: Path) -> str | None:
    """The line --check prints when the compose file a run would write is missing."""

    compose_file = checkout / "docker-compose.yml"
    if compose_file.is_file():
        return None
    return f"[neo4j] would write: {compose_file}"


def _state_dir_line(home: Path) -> str | None:
    """The line --check prints when the state directory it resolved does not exist."""

    if home.exists():
        return None
    return f"[state] would create directory: {home}"


def _falkor_store_line(store_path: Path, *, check: bool) -> str:
    """The `[falkor] embedded store:` line; --check adds a suffix when the store is missing.

    A location that cannot be used must not be advertised as creatable, and asking
    ``exists()`` about it can raise, so the suffix needs a clean location check first.
    """

    if not check:
        return f"[falkor] embedded store: {store_path}"
    would_create = (
        " (would be created)"
        if _falkor_location_problem(store_path) is None and not store_path.exists()
        else ""
    )
    return f"[falkor] embedded store: {store_path}{would_create}"


def _existing_ancestor(path: Path) -> Path:
    """The nearest ancestor of *path* (or *path* itself) that exists."""

    ancestor = path
    while not ancestor.exists() and ancestor.parent != ancestor:
        ancestor = ancestor.parent
    return ancestor


def _falkor_location_problem(store_path: Path) -> str | None:
    """Why the real embedded store path cannot be used, or ``None`` when it can.

    Reads the filesystem only: `menhir up --check` must not create a missing store, write an
    existing one, or take its lock. An OSError (an unreadable parent) is reported as a problem
    rather than escaping as a crash, and the returned string names the real path and the cause.
    """

    import os

    try:
        if store_path.exists():
            if not store_path.is_file():
                return f"embedded store {store_path} is not a regular file"
            if not os.access(store_path, os.R_OK | os.W_OK):
                return f"embedded store {store_path} is not readable and writable by this user"
            parent = store_path.parent
            if not os.access(parent, os.W_OK | os.X_OK):
                return f"the directory {parent} holding embedded store {store_path} is not writable"
            return None
        ancestor = _existing_ancestor(store_path.parent)
        if not ancestor.is_dir():
            return f"cannot create embedded store {store_path}: {ancestor} exists and is not a directory"
        if not os.access(ancestor, os.W_OK | os.X_OK):
            return f"cannot create embedded store {store_path}: {ancestor} is not writable"
        return None
    except OSError as exc:
        return f"embedded store {store_path} cannot be checked: {exc}"


def _copy_store_for_probe(store_path: Path, destination: Path) -> str | None:
    """Copy the real store to *destination* for the probe; return a problem string on failure.

    A failure to copy (a full disk, an unreadable lock file) must not lose the rest of the
    report, so OSError and ValueError become a problem string. A busy-store error stays an
    exception: a running owner is reported by the real probe, not as a copy failure.
    """

    from menhir.infrastructure.falkor_write_log import LeftoverServerError, has_marker
    from menhir.infrastructure.graph_backend import copy_embedded_store

    try:
        if not store_path.exists() and not has_marker(store_path):
            # Nothing to copy: the probe creates a new store at the scratch path. A write log
            # with no RDB beside it is not "nothing": the copy reports it.
            return None
        copy_embedded_store(store_path, destination)
    except (OSError, ValueError, LeftoverServerError) as exc:
        return f"copying embedded store {store_path} to a temporary directory for the check failed: {exc}"
    return None


def _probe_path_replacements(real_path: Path, scratch_path: Path) -> tuple[tuple[str, str], ...]:
    """(scratch, real) spellings to substitute in a probe message.

    Covers ``str(path)``, its resolved form, and the backslash-doubled spelling an OSError
    repr uses on Windows; a substring replace also covers derivatives such as ``<path>.lock``.
    """

    real_plain, scratch_plain = str(real_path), str(scratch_path)
    real_resolved, scratch_resolved = str(real_path.resolve()), str(scratch_path.resolve())
    pairs: list[tuple[str, str]] = []
    for real, scratch in (
        (real_plain, scratch_plain),
        (real_resolved, scratch_resolved),
        (real_plain.replace("\\", "\\\\"), scratch_plain.replace("\\", "\\\\")),
        (real_resolved.replace("\\", "\\\\"), scratch_resolved.replace("\\", "\\\\")),
    ):
        if scratch and scratch != real and (scratch, real) not in pairs:
            pairs.append((scratch, real))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return tuple(pairs)


def _rewrite_probe_path(text: str, replacements: tuple[tuple[str, str], ...]) -> str:
    for scratch, real in replacements:
        text = text.replace(scratch, real)
    return text


class _ScratchPathLogFilter(logging.Filter):
    """Rewrite the scratch probe path in a log message back to the real store path."""

    def __init__(self, replacements: tuple[tuple[str, str], ...]) -> None:
        super().__init__()
        self._replacements = replacements

    def filter(self, record: logging.LogRecord) -> bool:
        # Format now so the replacement also covers args (and an OSError's escaped path).
        record.msg = _rewrite_probe_path(record.getMessage(), self._replacements)
        record.args = ()
        return True


def _collect_scratch_probe(settings: object, real_path: Path, scratch_path: Path) -> object:
    """Run preflight on *scratch_path* but name *real_path* in its log and failures."""

    from menhir.core import collect_runtime_capabilities

    replacements = _probe_path_replacements(real_path, scratch_path)
    logger = logging.getLogger("menhir.core.runtime_preflight")
    scratch_filter = _ScratchPathLogFilter(replacements)
    logger.addFilter(scratch_filter)
    try:
        capabilities = collect_runtime_capabilities(
            replace(settings, falkor_db_path=str(scratch_path))
        )
    finally:
        logger.removeFilter(scratch_filter)
    original = tuple(getattr(capabilities, "failures", ()))
    failures = tuple(_rewrite_probe_path(failure, replacements) for failure in original)
    if failures == original:
        return capabilities
    return replace(capabilities, failures=failures)


def _store_not_ready(capabilities: object) -> object:
    """Report an unusable embedded store as a MISS whatever the scratch probe found.

    ``RuntimeCapabilities.startup_mode`` derives from the readiness flags, so clearing
    neo4j_ready keeps the header from contradicting the MISS row.
    """

    return replace(capabilities, neo4j_ready=False, neo4j_status="unreachable")


def _collect_capabilities(
    settings: object, *, check: bool, backend: str
) -> tuple[object, str | None]:
    """Run preflight, keeping --check from writing to the embedded Falkor store.

    Probing a missing Falkor path creates it, and closing an existing one saves it again, so
    the probe gets a scratch path inside a temporary directory, holding a copy of the store
    when there is one. Everything reported still uses the original *settings*.

    Returns the capabilities and, when the real store location cannot be used or the store
    could not be copied for the check, the problem to show on the falkor row. The real path is
    probed only when a running owner holds the store's lock.
    """

    from menhir.core import collect_runtime_capabilities

    if not (check and backend == "falkor"):
        return collect_runtime_capabilities(settings), None

    from menhir.infrastructure import graph_backend

    store_path = graph_backend.resolve_falkor_db_path(settings)
    with tempfile.TemporaryDirectory(prefix="menhir-check-") as scratch:
        probe_path = Path(scratch) / store_path.name
        problem = _falkor_location_problem(store_path)
        if problem is None:
            try:
                problem = _copy_store_for_probe(store_path, probe_path)
            except Exception as exc:
                if not graph_backend.is_store_busy_error(exc):
                    raise
                # A running server owns the store: the real probe stops at the same lock and
                # reports it, without opening the store.
                return collect_runtime_capabilities(settings), None
        if problem is None:
            return _collect_scratch_probe(settings, store_path, probe_path), None
        # A failed copy can leave a partial file behind, so the probe gets a path of its own.
        empty_path = Path(scratch) / f"empty-{store_path.name}"
        capabilities = _collect_scratch_probe(settings, store_path, empty_path)
        return _store_not_ready(capabilities), problem


def up(
    repo: Annotated[Path | None, typer.Option(help="Menhir source checkout (default: search from cwd).")] = None,
    check: Annotated[bool, typer.Option("--check", help="Report what would change and start, then stop; write and launch nothing.")] = False,
    provider: Annotated[str | None, typer.Option(help="Write a consistent LLM provider block into .env: local or openai.")] = None,
    compose_neo4j: Annotated[bool, typer.Option("--compose-neo4j", help="Start the root docker-compose.yml Neo4j and point .env at it.")] = False,
    wait_timeout: Annotated[float, typer.Option("--wait-timeout", help="Seconds to wait for Neo4j to answer.")] = DEFAULT_WAIT_TIMEOUT_S,
    host: Annotated[str | None, typer.Option(help="Bind address passed to serve.")] = None,
    port: Annotated[int | None, typer.Option(help="Bind port passed to serve.")] = None,
    allow_degraded: Annotated[
        bool,
        typer.Option(
            "--allow-degraded",
            help="Serve even when the extraction or embedding provider is a MISS (writes queue, nothing is enriched).",
        ),
    ] = False,
) -> None:
    """Bring Menhir up: env, Neo4j, preflight report, serve.

    Works from a source checkout or a plain install; without a checkout, configuration lives in
    MENHIR_STATE_DIR (default ~/.menhir).
    """

    import os

    from dotenv import load_dotenv

    try:
        checkout = find_home(repo or Path.cwd(), explicit=repo is not None, create=not check)

        if check:
            state_line = _state_dir_line(checkout)
            if state_line is not None:
                typer.echo(state_line)

        if compose_neo4j:
            from menhir.config.graph_backend_config import (
                resolve_effective_backend,
                resolve_env_file,
            )

            pre_backend = resolve_effective_backend(env_path=resolve_env_file(checkout))
            if pre_backend == "falkor":
                raise UpError(
                    "--compose-neo4j only applies to MENHIR_GRAPH_BACKEND=neo4j; "
                    "embedded FalkorDBLite needs no Neo4j container."
                )

        # 1. env (idempotent; never overwrites a filled-in secret)
        planned_env_text = ""
        if check:
            # --check writes nothing: plan the same updates and load the planned text.
            from menhir.cli.cli_setup_apply import preview_env_setup

            planned_env_text, changes = preview_env_setup(
                checkout, provider=provider, compose_neo4j=compose_neo4j
            )
        else:
            changes = apply_setup(
                checkout,
                create_env=True,
                configure_git_hooks=False,
                provider=provider,
                compose_neo4j=compose_neo4j,
            )
        for change in changes:
            typer.echo(f"[env] would change: {change}" if check else f"[env] {change}")
        from menhir.config.graph_backend_config import resolve_env_file

        # Pin resolved absolute ENV_FILE before loading configuration so no subsequent loader
        # (MemorySettings, graphiti_core, etc.) can read an unrelated bystander .env in cwd.
        resolved_env = resolve_env_file(checkout).resolve()
        prior_env_file = os.environ.get("ENV_FILE")
        os.environ["ENV_FILE"] = str(resolved_env)
        try:
            if check:
                # The planned text, not the file: on a fresh checkout .env does not exist yet.
                load_dotenv(stream=io.StringIO(planned_env_text), override=False)
            else:
                load_dotenv(resolved_env, override=False)

            from menhir.config import MemorySettings
            from menhir.core.runtime_preflight import last_neo4j_detail, probe_neo4j
            from menhir.infrastructure import graph_backend

            settings = MemorySettings.from_env()
            upgrade_needed = False

            backend = graph_backend.selected_graph_backend(settings)
            if backend == "falkor":
                if compose_neo4j:
                    raise UpError(
                        "--compose-neo4j only applies to MENHIR_GRAPH_BACKEND=neo4j; "
                        "embedded FalkorDBLite needs no Neo4j container."
                    )
                store_path = graph_backend.resolve_falkor_db_path(settings)
                typer.echo(_falkor_store_line(store_path, check=check))
            else:
                # 2. Neo4j via the root compose file, only when asked and only for a loopback URI
                upgraded = False
                if compose_neo4j:
                    if not neo4j_is_loopback(settings.neo4j_uri):
                        raise UpError(
                            f"--compose-neo4j only applies to a loopback NEO4J_URI; .env has {settings.neo4j_uri}."
                        )
                    if check:
                        write_line = _compose_write_line(checkout)
                        if write_line is not None:
                            typer.echo(write_line)
                        typer.echo("[neo4j] would run: docker compose up -d neo4j (skipped by --check)")
                        upgrade_needed = _check_upgrade_needed(checkout)
                    else:
                        started = start_compose_neo4j(checkout, host=host, port=port)
                        upgraded = started.upgraded
                        typer.echo(f"[neo4j] {started.description}")
                        if started.upgraded:
                            typer.echo(
                                f"[neo4j] backup is in {started.backup}; "
                                "keep it until the memories have been checked."
                            )

                # 3. wait for Bolt (skipped under --check when we did not start anything)
                if not check or not compose_neo4j:
                    wait_s = max(wait_timeout, _UPGRADE_WAIT_TIMEOUT_S) if upgraded else wait_timeout
                    if check:
                        typer.echo(f"[neo4j] probing {settings.neo4j_uri} ...")
                    else:
                        typer.echo(f"[neo4j] waiting up to {wait_s:.0f}s for {settings.neo4j_uri} ...")
                    connection = graph_backend.neo4j_connection_options(settings)
                    status = wait_for_neo4j(
                        uri=connection["uri"],
                        user=connection["user"],
                        password=connection["password"],
                        timeout_s=wait_s if not check else 0.0,
                        probe=probe_neo4j,
                    )
                    if status == "unauthorized":
                        typer.echo("[neo4j] reached, but it rejected NEO4J_USER/NEO4J_PASSWORD", err=True)
                    elif status == "unsupported_version":
                        typer.echo(f"[neo4j] {last_neo4j_detail()}", err=True)
                        if neo4j_is_loopback(settings.neo4j_uri):
                            typer.echo(
                                "[neo4j] if this Neo4j comes from Menhir's docker-compose.yml, "
                                "`menhir up --compose-neo4j` backs it up and upgrades it.",
                                err=True,
                            )
                    elif status != "ok":
                        typer.echo("[neo4j] not answering yet", err=True)

            # 4. preflight + tier report
            capabilities, store_problem = _collect_capabilities(settings, check=check, backend=backend)
            typer.echo(
                render_report(
                    tier_report(capabilities, settings, falkor_problem=store_problem),
                    capabilities.startup_mode,
                    backend=backend,
                )
            )
            degraded = cannot_enrich(capabilities) and not allow_degraded
            blocking = cannot_start(capabilities) or degraded
            if check:
                command = _up_command(
                    provider,
                    compose_neo4j,
                    repo=repo,
                    host=host,
                    port=port,
                    allow_degraded=allow_degraded,
                    wait_timeout=wait_timeout,
                )
                typer.echo(next_step_hint(blocking, backend=backend, command=command))
                raise typer.Exit(1 if blocking or upgrade_needed else 0)
            if blocking:
                message = "menhir up: fix the MISS lines above and re-run."
                if degraded and not cannot_start(capabilities):
                    message += (
                        " The server would start without a working extraction or embedding model;"
                        " pass --allow-degraded to serve anyway."
                    )
                typer.echo(message, err=True)
                raise typer.Exit(1)

            # 5. serve (foreground)
            from menhir.cli import serve as serve_command

            typer.echo(
                "[serve] starting. To verify end to end: write one SMOKE TEST memory into "
                "namespace 'smoke' with POST /api/memory?wait=true, recall it, then "
                "DELETE /api/namespace/smoke (README: 'Smoke test, then clean up')."
            )
            serve_command(host=host, port=port)
        finally:
            if prior_env_file is None:
                os.environ.pop("ENV_FILE", None)
            else:
                os.environ["ENV_FILE"] = prior_env_file
    except typer.Exit:
        raise
    except (SetupError, UpError, OSError, ValueError) as exc:
        typer.echo(f"menhir up failed: {exc}", err=True)
        raise typer.Exit(1) from exc


__all__ = [
    "DEFAULT_WAIT_TIMEOUT_S",
    "TierLine",
    "UpError",
    "cannot_enrich",
    "cannot_start",
    "compose_neo4j_up",
    "ensure_compose_file",
    "neo4j_is_loopback",
    "next_step_hint",
    "render_report",
    "report_readiness",
    "start_compose_neo4j",
    "tier_report",
    "up",
    "wait_for_neo4j",
]
