"""`menhir projections` -- operator commands for projection work held after an upgrade (#725). Thin Typer layer.

Connects to the graph from the configured Neo4j settings, like `menhir saga`. Needs no
extension code: resolving held work uses only the definition id and the shared-current version.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

projections_app = typer.Typer(
    name="projections",
    help="Inspect projection definitions and resolve work held for review after an upgrade.",
    no_args_is_help=True,
)

_DEFINITION = Annotated[str, typer.Option("--definition", help="Projection definition id.")]
_GENERATION = Annotated[int, typer.Option("--generation", help="The generation shown by `held`; must still match.")]
_BY = Annotated[str, typer.Option("--by", help="Operator name, recorded as the work's reason.")]


def _queue() -> Any:
    from menhir.config import MemorySettings
    from menhir.infrastructure.logging_config import configure_logging
    from menhir.infrastructure.neo4j import Neo4jRepository
    from menhir.infrastructure.projection_lifecycle_repository import (
        ProjectionLifecycleRepository,
    )

    configure_logging()
    settings = MemorySettings.from_env()
    graph = Neo4jRepository(
        uri=settings.neo4j_uri,
        database=settings.neo4j_database,
        user=settings.neo4j_user,
        password=settings.neo4j_password,
    )
    return ProjectionLifecycleRepository(graph)


def _emit(result: dict[str, Any]) -> None:
    typer.echo(json.dumps(result, indent=2, sort_keys=True, default=str))
    raise typer.Exit(0 if result.get("ok") else 1)


@projections_app.command("list")
def list_cmd() -> None:
    """List published definitions with pending, held and quarantined counts. Read-only."""
    from menhir.services import projection_operator

    _emit(projection_operator.list_definitions(_queue()))


@projections_app.command("held")
def held_cmd(
    definition: _DEFINITION,
    after: Annotated[str, typer.Option("--after", help="Continue after this work key.")] = "",
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 50,
) -> None:
    """List work held for review at older versions of one definition. Read-only."""
    from menhir.services import projection_operator

    _emit(projection_operator.list_held(_queue(), definition_id=definition, after=after, limit=limit))


@projections_app.command("migrate")
def migrate_cmd(work_key: str, generation: _GENERATION, by: _BY) -> None:
    """Requeue one held generation under the current version, keeping its target."""
    from menhir.services import projection_operator

    _emit(projection_operator.resolve_held(
        _queue(), work_key=work_key, generation=generation, action="migrate", by=by,
    ))


@projections_app.command("retire")
def retire_cmd(work_key: str, generation: _GENERATION, by: _BY) -> None:
    """Queue removal of one held target under the current version."""
    from menhir.services import projection_operator

    _emit(projection_operator.resolve_held(
        _queue(), work_key=work_key, generation=generation, action="retire", by=by,
    ))
