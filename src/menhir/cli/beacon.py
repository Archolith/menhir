"""``menhir beacon generate`` — local MVP Beacon generation command (issue #120).

A local operator command rather than an MCP tool: it writes a repository file
and shells out to a separately installed Beacon interpreter, so it stays out of
the agent-facing MCP surface while the MVP contract is being frozen.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

beacon_app = typer.Typer(
    name="beacon",
    help="Generate a Beacon manifest from an indexed local project.",
    no_args_is_help=True,
)

#: Exit code for an expected refusal: a stale or incomplete index ("re-ingest first"), a
#: freshness or CAS refusal, an unusable --beacon-python, a Beacon build/validate failure, or
#: a filesystem error while staging. These are operator outcomes, not crashes, so they print
#: one line and exit with a stable code. Anything else still propagates as a traceback.
EXIT_REFUSED = 2

#: Beacon's stderr is embedded in BeaconCompatError messages verbatim; cap what one refusal
#: line can carry so a chatty child cannot flood the terminal.
_MAX_MESSAGE_CHARS = 4096


def _reader() -> Any:
    """Connect to the configured graph and build the structure read surface."""
    from menhir.config.settings_model import MemorySettings
    from menhir.env_file import load_menhir_env
    from menhir.infrastructure.graph_backend import (
        build_graph_backend,
        open_graph_store,
        release_graph_store,
    )

    load_menhir_env()
    settings = MemorySettings.from_env()
    store = open_graph_store(settings)
    try:
        return build_graph_backend(store).structure(), store
    except BaseException:
        release_graph_store(store)
        raise


def _refuse(exc: BaseException) -> NoReturn:
    """Format and echo one refusal line, then exit with EXIT_REFUSED."""
    message = " ".join(str(exc).split()) or exc.__class__.__name__
    if len(message) > _MAX_MESSAGE_CHARS:
        message = message[:_MAX_MESSAGE_CHARS] + " [truncated]"
    typer.echo(f"beacon generate refused: {message}", err=True)
    raise typer.Exit(EXIT_REFUSED) from None


def _resolve_beacon_python(beacon_python: str) -> str:
    """Resolve a path against the cwd or a bare name on PATH; refuse a name not found."""
    if (
        "/" in beacon_python
        or "\\" in beacon_python
        or os.sep in beacon_python
        or Path(beacon_python).is_absolute()
    ):
        p = Path(beacon_python)
        if not p.is_absolute():
            p = Path.cwd() / p
        return str(p)
    found = shutil.which(beacon_python)
    if found is None:
        typer.echo(
            f"beacon generate refused: beacon python not found: {beacon_python}",
            err=True,
        )
        raise typer.Exit(EXIT_REFUSED) from None
    return str(Path(found).absolute())


@beacon_app.command()
def generate(
    project: Annotated[
        str, typer.Argument(help="Indexed project name in Menhir's graph.")
    ],
    repo: Annotated[
        str, typer.Option(help="Absolute repository root for the project.")
    ],
    beacon_python: Annotated[
        str,
        typer.Option(
            help="Python interpreter with a Beacon installed whose CLI supports build+validate (kept out of Menhir's env)."
        ),
    ],
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Refresh an existing generated manifest.")
    ] = False,
    expected_sha256: Annotated[
        str | None,
        typer.Option(
            "--expected-sha256",
            help="Digest of the existing generated manifest (refresh only).",
        ),
    ] = None,
) -> None:
    """Generate or refresh beacon.generated.yaml from Menhir-held project knowledge."""
    from menhir.infrastructure.graph_backend import (
        graph_driver_errors,
        is_store_busy_error,
        release_graph_store,
    )
    from menhir.infrastructure.logging_config import configure_logging
    from menhir.infrastructure.project_scanner_core import ScanReadError
    from menhir.services.beacon_compat import BeaconCompatError
    from menhir.services.beacon_generation import BeaconGenerationError, generate_beacon

    configure_logging()

    if not repo.strip():
        typer.echo("beacon generate refused: --repo must not be empty", err=True)
        raise typer.Exit(EXIT_REFUSED) from None
    repo_root = Path(repo)
    if not repo_root.is_absolute():
        repo_root = Path.cwd() / repo_root

    beacon_python = _resolve_beacon_python(beacon_python)

    neo4j = None
    try:
        reader, neo4j = _reader()
        outcome = generate_beacon(
            reader,
            project,
            repo_root,
            beacon_python=beacon_python,
            refresh=refresh,
            expected_sha256=expected_sha256,
        )
    except (
        BeaconGenerationError,
        BeaconCompatError,
        OSError,
        ValueError,
        ScanReadError,
        *graph_driver_errors(),
    ) as exc:
        _refuse(exc)
    except RuntimeError as exc:
        if not is_store_busy_error(exc):
            raise
        _refuse(exc)
    finally:
        if neo4j is not None:
            try:
                release_graph_store(neo4j)
            except Exception:
                logging.getLogger(__name__).warning("failed to close graph store", exc_info=True)

    verb = "created" if outcome.created else "refreshed"
    typer.echo(f"{verb} {outcome.output_path}")
    typer.echo(f"sha256: {outcome.sha256}")
    typer.echo(f"scan_fingerprint: {outcome.scan_fingerprint}")
    typer.echo(f"git_head: {outcome.git_head or 'none'}")
