"""`menhir secrets scan` -- count recognised credentials in a namespace. Read-only, no values."""

from __future__ import annotations

import json
from typing import Annotated

import typer

secrets_app = typer.Typer(
    name="secrets",
    help="Credential handling (#577).",
    no_args_is_help=True,
)

EXIT_FINDINGS = 1
EXIT_ERROR = 2


@secrets_app.command("scan")
def scan(
    namespace: Annotated[str, typer.Option("--namespace", help="Namespace to scan.")],
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Count stored memories holding a recognised credential, by type and kind.

    Read-only. Prints counts only, never a value. Exits 1 when anything is found.
    """
    from menhir.config.settings_model import MemorySettings
    from menhir.env_file import load_menhir_env
    from menhir.infrastructure.graph_backend import (
        build_graph_backend,
        is_store_busy_error,
        open_graph_store,
    )
    from menhir.services.secret_scan import scan_namespace

    load_menhir_env()
    settings = MemorySettings.from_env()
    try:
        with open_graph_store(settings) as store:
            report = scan_namespace(build_graph_backend(store), namespace)
    except Exception as exc:
        if is_store_busy_error(exc):
            typer.echo(
                "menhir secrets scan: the embedded store is owned by a running Menhir server; "
                "stop it to scan offline.",
                err=True,
            )
        else:
            typer.echo(f"menhir secrets scan failed ({type(exc).__name__}).", err=True)
        raise typer.Exit(EXIT_ERROR) from None
    payload = report.to_dict()
    if as_json:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(
            f"namespace={payload['namespace']} scanned={payload['nodes_scanned']} "
            f"with_hits={payload['nodes_with_hits']}"
        )
        for match in payload["matches"]:
            typer.echo(f"  {match['memory_type']:<14} {match['kind']:<28} {match['nodes']}")
    if report.nodes_with_hits:
        raise typer.Exit(EXIT_FINDINGS)
