"""Explicit Bolt and offline FalkorDBLite endpoints for snapshot replay."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ContextManager

import typer

if TYPE_CHECKING:
    from menhir.config import MemorySettings


def _rdb_path(path: Path) -> Path:
    if not path.is_absolute() or path.suffix.lower() != ".rdb":
        raise typer.BadParameter("use an absolute .rdb path for FalkorDBLite")
    return path.resolve()


def same_path(left: Path, right: Path) -> bool:
    if left.resolve() == right.resolve():
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


@dataclass(frozen=True)
class ReplayEndpoint:
    locator: str
    embedded_path: Path | None = None

    def reject_same_file(self, other: ReplayEndpoint) -> None:
        if self.embedded_path is not None and other.embedded_path is not None:
            if same_path(self.embedded_path, other.embedded_path):
                raise ValueError("the target is the source graph")

    def open_store(self, settings: MemorySettings, *, read_only: bool) -> ContextManager[Any]:
        from menhir.infrastructure.graph_backend import open_graph_snapshot

        return open_graph_snapshot(
            settings, uri=self.locator, embedded_path=self.embedded_path, read_only=read_only
        )


def parse_replay_endpoint(value: str) -> ReplayEndpoint:
    if value.startswith("falkor:"):
        return ReplayEndpoint(value, _rdb_path(Path(value.removeprefix("falkor:"))))
    from menhir.cli.ingest_plan import require_direct_bolt_uri

    require_direct_bolt_uri(value)
    return ReplayEndpoint(value)


def initialize_replay_target(path: Path, *, source: Path | None = None) -> tuple[str, str]:
    """Publish a complete RDB without replacing an existing file."""
    from menhir.infrastructure.graph_backend import initialize_embedded_graph_snapshot

    return initialize_embedded_graph_snapshot(
        _rdb_path(path), source=_rdb_path(source) if source is not None else None
    )


def ingest_replay_init(
    destination: Annotated[Path, typer.Argument(help="New absolute RDB path.")],
    from_rdb: Annotated[
        Path | None, typer.Option(help="Create an identity-stamped copy of this offline RDB.")
    ] = None,
    offline_snapshot: Annotated[
        bool, typer.Option(help="Attest that no Menhir runtime is attached to the source RDB.")
    ] = False,
) -> None:
    """Initialize an empty FalkorDBLite replay target or stamp a frozen copy."""
    if from_rdb is not None and not offline_snapshot:
        raise typer.BadParameter("--from-rdb requires --offline-snapshot")
    try:
        store_id, _ = initialize_replay_target(destination, source=from_rdb)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(store_id)
