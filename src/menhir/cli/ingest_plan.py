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


def require_direct_bolt_uri(snapshot_uri: str) -> None:
    """A snapshot is named by an explicit Bolt URI, never the configured default."""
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
        from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS, REGISTRY

        report["compatibility"] = plan(
            snapshot, desired, REGISTRY, declared=DECLARED_STAGE_VERSIONS
        )
    typer.echo(json.dumps(report, indent=2))


def ingest_export(
    contract: Annotated[
        Path,
        typer.Argument(help="Native manifest declaring the snapshot and namespaces."),
    ],
    snapshot_uri: Annotated[
        str, typer.Argument(help="Direct Bolt URI or falkor:<absolute .rdb path> of the restored snapshot.")
    ],
    sidecar: Annotated[
        Path | None,
        typer.Option(
            help="The snapshot's telemetry sidecar, for retained-observation counts. "
            "Without it those counts are unknown."
        ),
    ] = None,
    offline_snapshot: Annotated[
        bool,
        typer.Option(
            "--offline-snapshot",
            help="Confirm that the FalkorDBLite snapshot is frozen and no Menhir runtime uses it.",
        ),
    ] = False,
) -> None:
    """Export aggregate runtime receipt counts as a planner-compatible JSON manifest."""
    from menhir.cli.replay_endpoint import parse_replay_endpoint

    try:
        declared = load_export_contract(contract)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("contract", error)
    endpoint = parse_replay_endpoint(snapshot_uri)
    if endpoint.embedded_path is not None and not offline_snapshot:
        raise typer.BadParameter(
            "confirm the FalkorDBLite snapshot is frozen with --offline-snapshot",
            param_hint="--offline-snapshot",
        )

    try:
        from menhir.config import MemorySettings
        from menhir.infrastructure.graph_backend import (
            build_graph_backend,
            graph_driver_errors,
        )
        from menhir.infrastructure.ingest_receipt_inventory import read_graphiti_coverage
        from menhir.infrastructure.providers import ProviderConfig
        from menhir.services.embedding_identity import comparable_model
        from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS
        from menhir.services.source_embedding_repair import MAX_EPISODE_FAILURES

        read_errors = (*graph_driver_errors(), ValueError)
        if endpoint.embedded_path is not None:
            read_errors += (ImportError, RuntimeError)
            try:
                from redis.exceptions import RedisError
            except ImportError:
                pass
            else:
                read_errors += (RedisError,)
        settings = MemorySettings.from_env()
        # The embedder recall uses; unresolved leaves coverage unknown.
        embedding_model = comparable_model(
            ProviderConfig.for_graphiti_embedder(settings).embed_model
        )
    except (ImportError, OSError, ValueError) as error:
        typer.echo(
            f"Could not configure snapshot export ({type(error).__name__}).",
            err=True,
        )
        raise typer.Exit(1) from None
    try:
        with endpoint.open_store(settings, read_only=True) as graph:
            backend = build_graph_backend(graph)
            inventory, embedding_coverage = backend.read_snapshot_receipts(
                declared.namespaces,
                max_embedding_failures=MAX_EPISODE_FAILURES,
                embedding_model=embedding_model,
            )
            graphiti_coverage = read_graphiti_coverage(
                graph,
                declared.namespaces,
                declared_version=DECLARED_STAGE_VERSIONS["graphiti"],
            )
            identity = backend.snapshot_store_identity()
            store_id = identity[0] if identity is not None else None
    except read_errors as error:
        typer.echo(
            f"Could not read snapshot receipt inventory ({type(error).__name__}).",
            err=True,
        )
        raise typer.Exit(1) from None

    inventory = _with_observation_counts(inventory, sidecar)

    # The contract carries operator declarations. Only stages with an observed per-unit receipt keep
    # coverage: source-memory vectors and the #469 Graphiti queue receipt. Every other declared stage
    # is dropped, because matching identifiers or artifact counts do not prove its coverage.
    stages = {}
    record = declared.stages.get("embeddings")
    if record is not None:
        coverage = None if not record.enabled else embedding_coverage
        if (
            coverage is not None
            and record.version != DECLARED_STAGE_VERSIONS["embeddings"]
        ):
            # The receipts speak to this build's version, not the one the contract declares.
            coverage = coverage.model_copy(
                update={
                    "outcomes": {"stale": coverage.expected} if coverage.expected else {}
                }
            )
        stages["embeddings"] = record.model_copy(update={"coverage": coverage})
    record = declared.stages.get("graphiti")
    if record is not None:
        coverage = None if not record.enabled else graphiti_coverage
        if (
            coverage is not None
            and record.version != DECLARED_STAGE_VERSIONS["graphiti"]
        ):
            # The receipts speak to this build's version, not the one the contract declares.
            coverage = coverage.model_copy(
                update={"outcomes": {"stale": coverage.expected} if coverage.expected else {}}
            )
        stages["graphiti"] = record.model_copy(update={"coverage": coverage})
    exported = declared.model_copy(
        update={"stages": stages, "receipt_inventory": inventory, "store_id": store_id}
    )
    typer.echo(exported.model_dump_json(indent=2))


def _with_observation_counts(inventory, sidecar: Path | None):  # type: ignore[no-untyped-def]
    """Fill retained-observation counts for each non-withheld namespace from ``sidecar``.

    Only an explicit sidecar is read: this process's default telemetry DB belongs to whatever
    store it serves, not to the snapshot. No sidecar, or an unreadable one, stays None.
    """
    if sidecar is None:
        return inventory
    import sqlite3

    from menhir.infrastructure.graphiti_observation_store import observation_counts

    live = [ns for ns, counts in inventory.by_namespace.items() if counts is not None]
    try:
        found = observation_counts(live, db_path=sidecar) if live else None
    except (sqlite3.Error, OSError):
        found = None
    if not found:
        return inventory
    by_namespace = dict(inventory.by_namespace)
    for ns, (obs, vec) in found.items():
        by_namespace[ns] = by_namespace[ns].model_copy(
            update={"graphiti_observations": obs, "graphiti_replay_vectors": vec}
        )
    return inventory.model_copy(update={"by_namespace": by_namespace})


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
