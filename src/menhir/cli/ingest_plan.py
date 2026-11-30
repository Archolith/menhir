"""Inspect saved ingest manifests and export aggregate snapshot receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, NoReturn, get_args
from urllib.parse import urlsplit

import typer
from pydantic import ValidationError

from menhir.domain.ingest_manifest import (
    LEGACY_VERSION,
    Outcome,
    Stage,
    census,
    declared_field_names,
    load_export_contract,
    load_snapshot,
    load_target,
    plan,
)


def ingest_plan(
    source: Annotated[Path, typer.Argument(help="Local source snapshot manifest.")],
    target: Annotated[
        Path | None, typer.Argument(help="Optional target versioned contract.")
    ] = None,
) -> None:
    """Report saved stage coverage and dry-run compatibility. No graph or model calls."""
    try:
        snapshot = load_snapshot(source)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("source", error)
    report: dict[str, object] = {"dry_run": True, "source": census(snapshot)}
    if target is not None:
        try:
            desired = load_target(target)
        except (OSError, ValueError, RecursionError) as error:
            _invalid_manifest("target", error)
        from menhir.services.ingest_stage_contracts import REGISTRY

        report["compatibility"] = plan(snapshot, desired, REGISTRY)
    typer.echo(json.dumps(report, indent=2))


def ingest_export(
    contract: Annotated[
        Path,
        typer.Argument(help="Native manifest declaring the snapshot and namespaces."),
    ],
    snapshot_uri: Annotated[
        str, typer.Argument(help="Explicit Bolt URI of the restored snapshot.")
    ],
) -> None:
    """Export aggregate runtime receipt counts as a planner-compatible JSON manifest."""
    try:
        declared = load_export_contract(contract)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("contract", error)
    try:
        uri = urlsplit(snapshot_uri)
        valid = (
            uri.scheme in {"bolt", "bolt+s", "bolt+ssc"}
            and uri.hostname
            and uri.port
            and uri.username is None
            and uri.path in {"", "/"}
            and not uri.query
            and not uri.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise typer.BadParameter(
            "use a direct Bolt URI with an explicit port and separate credentials",
            param_hint="snapshot_uri",
        )

    try:
        from neo4j.exceptions import DriverError, Neo4jError

        from menhir.config import MemorySettings
        from menhir.infrastructure.ingest_receipt_inventory import (
            read_receipt_inventory,
        )
        from menhir.infrastructure.neo4j import Neo4jRepository

        settings = MemorySettings.from_env()
    except (ImportError, OSError, ValueError) as error:
        typer.echo(
            f"Could not configure snapshot export ({type(error).__name__}).",
            err=True,
        )
        raise typer.Exit(1) from None
    try:
        with Neo4jRepository(
            uri=snapshot_uri,
            database=settings.neo4j_database,
            user=settings.neo4j_user,
            password=settings.neo4j_password,
        ) as graph:
            inventory = read_receipt_inventory(graph, declared.namespaces)
    except (DriverError, Neo4jError, OSError, ValueError) as error:
        typer.echo(
            f"Could not read snapshot receipt inventory ({type(error).__name__}).",
            err=True,
        )
        raise typer.Exit(1) from None

    # The contract carries operator declarations. The inventory was observed, but neither
    # matching identifiers nor valid artifact counts prove a stage's coverage or dependencies.
    exported = declared.model_copy(
        update={"stages": {}, "receipt_inventory": inventory}
    )
    typer.echo(exported.model_dump_json(indent=2))


def _safe_location(loc: tuple[int | str, ...]) -> str:
    # Dict keys and unknown field names are caller-supplied. Keep only declared names.
    known = (
        declared_field_names()
        | set(get_args(Stage))
        | set(get_args(Outcome))
        | {LEGACY_VERSION, "[key]"}
    )
    return ".".join(
        str(part) if isinstance(part, int) or part in known else "<key>"
        for part in loc
    )


def _invalid_manifest(
    role: str, error: OSError | ValueError | RecursionError
) -> NoReturn:
    if isinstance(error, ValidationError):
        # A manifest may contain local metadata. Report the invalid location without echoing
        # the supplied values into terminal logs.
        errors = error.errors(
            include_input=False, include_context=False, include_url=False
        )
        detail = "; ".join(
            f"{_safe_location(issue['loc']) or 'manifest'} ({issue['type']})"
            for issue in errors
        )
    elif isinstance(error, (json.JSONDecodeError, UnicodeError, RecursionError)):
        detail = "manifest must be valid JSON"
    elif isinstance(error, OSError):
        detail = error.strerror or type(error).__name__
    else:
        detail = str(error)
    raise typer.BadParameter(detail, param_hint=role) from None
