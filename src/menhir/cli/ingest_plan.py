"""Inspect local ingest-generation evidence without opening a backend connection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from pydantic import ValidationError

from menhir.domain.ingest_manifest import census, load_snapshot, load_target, plan


def ingest_plan(
    source: Annotated[Path, typer.Argument(help="Local source snapshot manifest.")],
    target: Annotated[
        Path | None, typer.Argument(help="Optional target versioned contract.")
    ] = None,
) -> None:
    """Report saved stage coverage and dry-run compatibility. No graph or model calls."""
    try:
        snapshot = load_snapshot(source)
    except (OSError, ValueError) as error:
        _invalid_manifest("source", error)
    report: dict[str, object] = {"dry_run": True, "source": census(snapshot)}
    if target is not None:
        try:
            desired = load_target(target)
        except (OSError, ValueError) as error:
            _invalid_manifest("target", error)
        report["compatibility"] = plan(snapshot, desired)
    typer.echo(json.dumps(report, indent=2))


def _invalid_manifest(role: str, error: OSError | ValueError) -> NoReturn:
    if isinstance(error, ValidationError):
        # A manifest may contain local metadata. Report the invalid location without echoing
        # the supplied values into terminal logs.
        errors = error.errors(
            include_input=False, include_context=False, include_url=False
        )
        detail = "; ".join(
            f"{'.'.join(map(str, issue['loc'])) or 'manifest'} ({issue['type']})"
            for issue in errors
        )
    elif isinstance(error, (json.JSONDecodeError, UnicodeError)):
        detail = "manifest must be valid JSON"
    elif isinstance(error, OSError):
        detail = error.strerror or type(error).__name__
    else:
        detail = str(error)
    raise typer.BadParameter(detail, param_hint=role) from None
