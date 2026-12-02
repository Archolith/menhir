"""`menhir projections` -- operator commands for projection work held after an upgrade (#725). Thin Typer layer.

Connects to the graph from the Neo4j settings in the environment or Menhir's ``.env``, like
the other operator commands. Needs no extension code: resolving held work uses only the
definition id and the version the operator inspected. Output is JSON. Exit status: 0 done,
1 refused (``ok: false``, nothing changed), 2 a usage error (Typer), 3 failed (for example
Neo4j unreachable).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import typer

projections_app = typer.Typer(
    name="projections",
    help="Inspect projection definitions and resolve work held for review after an upgrade.",
    no_args_is_help=True,
)

_DEFINITION = Annotated[str, typer.Option("--definition", help="Projection definition id.")]
_GENERATION = Annotated[int, typer.Option("--generation", help="The generation shown by `held`; must still match.")]
_CURRENT = Annotated[
    int,
    typer.Option("--current-version", help="The current_version shown by `held`; must still be current."),
]
_BY = Annotated[str, typer.Option("--by", help="Operator name (printable, at most 100 characters), recorded as the work's reason.")]


@contextmanager
def _queue() -> Iterator[Any]:
    from menhir.config import MemorySettings
    from menhir.env_file import load_menhir_env
    from menhir.infrastructure.logging_config import configure_logging
    from menhir.infrastructure.neo4j import Neo4jRepository
    from menhir.infrastructure.projection_lifecycle_repository import (
        ProjectionLifecycleRepository,
    )

    load_menhir_env()
    configure_logging()
    settings = MemorySettings.from_env()
    with Neo4jRepository(
        uri=settings.neo4j_uri,
        database=settings.neo4j_database,
        user=settings.neo4j_user,
        password=settings.neo4j_password,
    ) as graph:
        yield ProjectionLifecycleRepository(graph)


def _emit(result: dict[str, Any]) -> None:
    typer.echo(json.dumps(result, indent=2, sort_keys=True, default=str))
    raise typer.Exit(0 if result.get("ok") else 1)


def _run(operation: Callable[[Any], dict[str, Any]]) -> None:
    try:
        with _queue() as queue:
            result = operation(queue)
    except Exception as exc:  # noqa: BLE001 -- every failure is reported as JSON with exit 3
        typer.echo(json.dumps({"ok": False, "failed": True, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        raise typer.Exit(3) from exc
    _emit(result)


@projections_app.command("list")
def list_cmd() -> None:
    """List published definitions: pending, held and quarantined counts, and each host's last upgrade pass. Read-only."""
    from menhir.services import projection_operator

    _run(projection_operator.list_definitions)


@projections_app.command("held")
def held_cmd(
    definition: _DEFINITION,
    after: Annotated[str, typer.Option("--after", help="Continue after this work key.")] = "",
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 50,
) -> None:
    """List work held for review at older versions of one definition, in work-key order.

    Changes nothing except that a malformed held row it meets is quarantined.
    """
    from menhir.services import projection_operator

    _run(lambda queue: projection_operator.list_held(queue, definition_id=definition, after=after, limit=limit))


@projections_app.command("quarantined")
def quarantined_cmd(
    definition: _DEFINITION,
    after: Annotated[str, typer.Option("--after", help="Continue after this work key.")] = "",
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 50,
) -> None:
    """List quarantined (malformed) work of one definition, as stored. Read-only."""
    from menhir.services import projection_operator

    _run(lambda queue: projection_operator.list_quarantined(queue, definition_id=definition, after=after, limit=limit))


@projections_app.command("migrate")
def migrate_cmd(work_key: str, generation: _GENERATION, current_version: _CURRENT, by: _BY) -> None:
    """Requeue one held generation under the current version, keeping its target."""
    from menhir.services import projection_operator

    _run(lambda queue: projection_operator.resolve_held(
        queue, work_key=work_key, generation=generation, current_version=current_version,
        action="migrate", by=by,
    ))


@projections_app.command("retire")
def retire_cmd(
    work_key: str,
    generation: _GENERATION,
    current_version: _CURRENT,
    by: _BY,
    apply: Annotated[bool, typer.Option("--apply", help="Queue the removal. Without it, only check and report.")] = False,
) -> None:
    """Queue removal of one held target under the current version. A dry run unless --apply."""
    from menhir.services import projection_operator

    _run(lambda queue: projection_operator.resolve_held(
        queue, work_key=work_key, generation=generation, current_version=current_version,
        action="retire", by=by, apply=apply,
    ))
