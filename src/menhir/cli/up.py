"""`menhir up`: one command from a fresh checkout to a running server.

Composes steps that already exist -- `setup` (env), the root compose file (Neo4j), preflight
(`check`), and `serve` -- and adds only what sat between them: a bounded wait for Bolt after
`docker compose up`, and a tier report that names the `.env` key behind each missing
capability instead of a stack trace.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

import typer

from menhir.cli.setup import SetupError, apply_setup, find_home

DEFAULT_WAIT_TIMEOUT_S = 60.0
_POLL_INTERVAL_S = 2.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class UpError(RuntimeError):
    """Raised when `menhir up` cannot continue safely."""


def neo4j_is_loopback(uri: str) -> bool:
    host = (urlparse(uri).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def compose_neo4j_up(repo: Path, *, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> str:
    """Start the root compose file's Neo4j service. Returns a one-line description."""

    compose_file = repo / "docker-compose.yml"
    if not compose_file.is_file():
        # Outside a checkout there is no repository compose file, so write the bundled one
        # into the same directory `.env` lives in. Its credentials are COMPOSE_NEO4J_KEYS,
        # which setup has already written to `.env`.
        from menhir.cli.setup import _GENERATED_COMPOSE

        try:
            compose_file.write_text(_GENERATED_COMPOSE, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise UpError(f"--compose-neo4j needs {compose_file}, which could not be written: {exc}") from exc
    try:
        result = run(
            ["docker", "compose", "-f", str(compose_file), "up", "-d", "neo4j"],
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

    Returns the last probe outcome (``ok`` / ``unauthorized`` / ``unreachable``). A refused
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


def tier_report(capabilities: object, settings: object) -> list[TierLine]:
    """Map a RuntimeCapabilities snapshot to lines that say what to set."""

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
            'pip install "archolith-menhir[falkor]" and verify MENHIR_FALKOR_PATH is writable',
        )
        if backend == "falkor"
        else TierLine(
            "neo4j: reachable",
            bool(getattr(capabilities, "neo4j_ready", False)),
            "NEO4J_USER / NEO4J_PASSWORD were rejected by the server -- fix the credentials"
            if getattr(capabilities, "neo4j_status", "") == "unauthorized"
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


def _up_command(provider: str | None, compose_neo4j: bool) -> str:
    """Rebuild the `menhir up` command from the options --check planned but did not save."""

    parts = ["menhir up"]
    if provider:
        parts.append(f"--provider {provider}")
    if compose_neo4j:
        parts.append("--compose-neo4j")
    return " ".join(parts)


def _collect_capabilities(settings: object, *, check: bool, backend: str) -> object:
    """Run preflight, keeping --check from writing to the embedded Falkor store.

    Probing a missing Falkor path creates it, and closing an existing one saves it again, so
    the probe gets a scratch path inside a temporary directory, holding a copy of the store
    when there is one. Everything reported still uses the original *settings*.
    """

    from menhir.core import collect_runtime_capabilities

    if not (check and backend == "falkor"):
        return collect_runtime_capabilities(settings)

    from menhir.infrastructure import graph_backend

    from menhir.infrastructure.falkor import FalkorLiteRepository, FalkorStoreBusy

    store_path = graph_backend.resolve_falkor_db_path(settings)
    with tempfile.TemporaryDirectory(prefix="menhir-check-") as scratch:
        probe_path = Path(scratch) / store_path.name
        if store_path.exists():
            source = FalkorLiteRepository(store_path)
            try:
                if source.lock_path.exists():
                    with source.frozen_snapshot_copy(probe_path):
                        pass
                else:
                    # Every owner creates the lock file before opening the store, so none has it
                    # open; taking the lock here would leave a new file behind.
                    shutil.copyfile(store_path, probe_path)
            except FalkorStoreBusy:
                # A running server owns the store: the real probe stops at the same lock and
                # reports it, without opening the store.
                return collect_runtime_capabilities(settings)
        return collect_runtime_capabilities(replace(settings, falkor_db_path=str(probe_path)))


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
            from menhir.core.runtime_preflight import probe_neo4j
            from menhir.infrastructure import graph_backend

            settings = MemorySettings.from_env()

            backend = graph_backend.selected_graph_backend(settings)
            if backend == "falkor":
                if compose_neo4j:
                    raise UpError(
                        "--compose-neo4j only applies to MENHIR_GRAPH_BACKEND=neo4j; "
                        "embedded FalkorDBLite needs no Neo4j container."
                    )
                store_path = graph_backend.resolve_falkor_db_path(settings)
                would_create = " (would be created)" if check and not store_path.exists() else ""
                typer.echo(f"[falkor] embedded store: {store_path}{would_create}")
            else:
                # 2. Neo4j via the root compose file, only when asked and only for a loopback URI
                if compose_neo4j:
                    if not neo4j_is_loopback(settings.neo4j_uri):
                        raise UpError(
                            f"--compose-neo4j only applies to a loopback NEO4J_URI; .env has {settings.neo4j_uri}."
                        )
                    if check:
                        typer.echo("[neo4j] would run: docker compose up -d neo4j (skipped by --check)")
                    else:
                        typer.echo(f"[neo4j] {compose_neo4j_up(checkout)}")

                # 3. wait for Bolt (skipped under --check when we did not start anything)
                if not check or not compose_neo4j:
                    if check:
                        typer.echo(f"[neo4j] probing {settings.neo4j_uri} ...")
                    else:
                        typer.echo(f"[neo4j] waiting up to {wait_timeout:.0f}s for {settings.neo4j_uri} ...")
                    connection = graph_backend.neo4j_connection_options(settings)
                    status = wait_for_neo4j(
                        uri=connection["uri"],
                        user=connection["user"],
                        password=connection["password"],
                        timeout_s=wait_timeout if not check else 0.0,
                        probe=probe_neo4j,
                    )
                    if status == "unauthorized":
                        typer.echo("[neo4j] reached, but it rejected NEO4J_USER/NEO4J_PASSWORD", err=True)
                    elif status != "ok":
                        typer.echo("[neo4j] not answering yet", err=True)

            # 4. preflight + tier report
            capabilities = _collect_capabilities(settings, check=check, backend=backend)
            typer.echo(render_report(tier_report(capabilities, settings), capabilities.startup_mode, backend=backend))
            degraded = cannot_enrich(capabilities) and not allow_degraded
            blocking = cannot_start(capabilities) or degraded
            if check:
                command = _up_command(provider, compose_neo4j)
                typer.echo(next_step_hint(blocking, backend=backend, command=command))
                raise typer.Exit(1 if blocking else 0)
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
    "neo4j_is_loopback",
    "next_step_hint",
    "render_report",
    "report_readiness",
    "tier_report",
    "up",
    "wait_for_neo4j",
]
