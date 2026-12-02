"""``menhir ingest-apply``: approved, budgeted stage work on a restored snapshot (ADR 0011).

Benchmark and offline use only. There is no MCP tool and no scheduler job for it. Stages:
``embeddings`` re-embeds source memories; ``projections`` rebuilds scalar Views.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Annotated, Literal

import typer

from menhir.cli.ingest_plan import _invalid_manifest, require_direct_bolt_uri


def ingest_apply(
    source: Annotated[Path, typer.Argument(help="Exported source snapshot manifest.")],
    target: Annotated[Path, typer.Argument(help="Target versioned contract.")],
    snapshot_uri: Annotated[
        str, typer.Argument(help="Explicit Bolt URI of the restored snapshot.")
    ],
    stage: Annotated[
        Literal["embeddings", "projections"],
        typer.Option(help="The one stage to work on."),
    ],
    namespace: Annotated[
        list[str], typer.Option("--namespace", help="Namespace in scope; repeat for more.")
    ],
    apply_: Annotated[
        bool, typer.Option("--apply", help="Write. Without it the run is a dry run.")
    ] = False,
    approval_sha: Annotated[
        str | None, typer.Option(help="The manifest SHA the dry run printed.")
    ] = None,
    max_embed_calls: Annotated[
        int | None, typer.Option(help="Embeddings: embed calls this invocation may make.")
    ] = None,
    max_rebuilds: Annotated[
        int | None, typer.Option(help="Projections: View rebuilds this invocation may run.")
    ] = None,
    as_of: Annotated[
        str | None,
        typer.Option(help="Projections: pinned evaluation time, ISO with an offset."),
    ] = None,
    offline_snapshot: Annotated[
        bool,
        typer.Option(
            "--offline-snapshot",
            help="Attest that no Menhir runtime or scheduler is attached to this graph.",
        ),
    ] = False,
    journal_db: Annotated[
        Path | None, typer.Option(help="Run journal database (defaults to the telemetry DB).")
    ] = None,
) -> None:
    """Re-embed source memories, or rebuild scalar Views, on a restored snapshot after approval."""
    from menhir.domain.ingest_manifest import Snapshot, load_snapshot, load_target
    from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS

    require_direct_bolt_uri(snapshot_uri)
    try:
        exported = load_snapshot(source)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("source", error)
    try:
        desired = load_target(target)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("target", error)
    if not isinstance(exported, Snapshot):
        raise typer.BadParameter("a legacy inventory has no snapshot identity", param_hint="source")
    if exported.dataset_sha256 != desired.dataset_sha256 or set(exported.namespaces) != set(
        desired.namespaces
    ):
        raise typer.BadParameter("source and target name different datasets or scopes")
    scope = sorted(set(namespace))
    if not scope or not set(scope) <= set(exported.namespaces):
        raise typer.BadParameter(
            "every --namespace must be in the snapshot's declared scope", param_hint="namespace"
        )
    record = desired.stages.get(stage)
    if record is None or not record.enabled:
        raise typer.BadParameter(f"the target does not enable {stage}", param_hint="target")
    if record.version != DECLARED_STAGE_VERSIONS[stage]:
        raise typer.BadParameter(
            f"the target declares {stage} version {record.version}; this build writes "
            f"{DECLARED_STAGE_VERSIONS[stage]}",
            param_hint="target",
        )
    if stage == "projections" and as_of is None:
        raise typer.BadParameter("--stage projections needs --as-of", param_hint="as_of")
    if apply_:
        budget = (
            ("--max-embed-calls", max_embed_calls)
            if stage == "embeddings"
            else ("--max-rebuilds", max_rebuilds)
        )
        missing = [
            flag
            for flag, value in (
                ("--approval-sha", approval_sha),
                budget,
                ("--offline-snapshot", offline_snapshot or None),
            )
            if value is None
        ]
        if missing:
            raise typer.BadParameter(f"--apply needs {', '.join(missing)}")
    if stage == "projections":
        raise typer.Exit(
            _run_projections(
                exported=exported,
                snapshot_uri=snapshot_uri,
                scope=scope,
                apply_=apply_,
                approval_sha=approval_sha,
                max_rebuilds=max_rebuilds,
                as_of=str(as_of),
                journal_db=journal_db,
            )
        )
    code = _run(
        exported=exported,
        snapshot_uri=snapshot_uri,
        scope=scope,
        apply_=apply_,
        approval_sha=approval_sha,
        max_embed_calls=max_embed_calls,
        journal_db=journal_db,
        declared_inputs=record.inputs_sha256,
    )
    raise typer.Exit(code)


def _run(
    *,
    exported,
    snapshot_uri: str,
    scope: list[str],
    apply_: bool,
    approval_sha: str | None,
    max_embed_calls: int | None,
    journal_db: Path | None,
    declared_inputs: str,
) -> int:
    from neo4j.exceptions import DriverError, Neo4jError

    from menhir.config import MemorySettings
    from menhir.infrastructure.embedding_dimensions import configured_embedding_dimension
    from menhir.infrastructure.episode_repository import EpisodeRepository
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunError, IngestApplyRunStore
    from menhir.infrastructure.neo4j import Neo4jRepository
    from menhir.infrastructure.providers import ProviderConfig
    from menhir.services import ingest_apply as service
    from menhir.services.embedding_identity import comparable_model

    settings = MemorySettings.from_env()
    model = comparable_model(ProviderConfig.for_graphiti_embedder(settings).embed_model)
    if model is None:
        typer.echo("The embedder model is unresolved; set the snapshot's embedder.", err=True)
        return 2
    dimension = configured_embedding_dimension(model)
    refusal = embedder_refusal(
        declared_inputs, service.embeddings_inputs_sha256(model=model, dimension=dimension),
        model=model, dimension=dimension,
    )
    if refusal:
        typer.echo(f"Refused: {refusal}", err=True)
        return 2
    try:
        with Neo4jRepository(
            uri=snapshot_uri,
            database=settings.neo4j_database,
            user=settings.neo4j_user,
            password=settings.neo4j_password,
        ) as graph:
            repo = EpisodeRepository(graph)
            snapshot = service.snapshot_identity(
                graph,
                generation=exported.generation,
                dataset_sha256=exported.dataset_sha256,
                database=settings.neo4j_database,
            )
            _check_store(exported, snapshot, service.ApplyRefused)
            if not apply_:
                report = service.dry_run(
                    repo, snapshot=snapshot, namespaces=scope, model=model, dimension=dimension
                )
                typer.echo(json.dumps(report, indent=2))
                return 0
            embed, embed_batch = _openai_embedder(settings, model)
            store = (
                IngestApplyRunStore(db_path=journal_db) if journal_db else IngestApplyRunStore()
            )

            def progress(report) -> None:
                print(
                    f"ingest-apply: calls {report.embed_calls}, written {report.written}, "
                    f"refused {report.refused}, failed {report.failed}",
                    file=sys.stderr,
                    flush=True,
                )

            result = asyncio.run(
                service.apply(
                    repo,
                    store,
                    approval_sha256=str(approval_sha),
                    snapshot=snapshot,
                    namespaces=scope,
                    model=model,
                    embed=embed,
                    max_embed_calls=int(max_embed_calls or 0),
                    owner_token=f"ingest-apply:{uuid.uuid4().hex}",
                    progress=progress,
                    dimension=dimension,
                    embed_batch=embed_batch,
                )
            )
            typer.echo(json.dumps(result.as_dict(), indent=2))
            return 0 if result.state == "APPLIED" else 3
    except (service.ApplyRefused, IngestApplyRunError) as refused:
        typer.echo(f"Refused: {refused}", err=True)
        return 2
    except (DriverError, Neo4jError, OSError) as error:
        typer.echo(_graph_error_message(error), err=True)
        return 1


def _run_projections(
    *,
    exported,
    snapshot_uri: str,
    scope: list[str],
    apply_: bool,
    approval_sha: str | None,
    max_rebuilds: int | None,
    as_of: str,
    journal_db: Path | None,
) -> int:
    from neo4j.exceptions import DriverError, Neo4jError

    from menhir.config import MemorySettings
    from menhir.core.bootstrap import build_graph_adapter
    from menhir.infrastructure.episode_repository import EpisodeRepository
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunError, IngestApplyRunStore
    from menhir.infrastructure.neo4j import Neo4jRepository
    from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository
    from menhir.services import ingest_apply as embeddings
    from menhir.services import ingest_apply_projections as service
    from menhir.services.view_projection_repair import ViewProjectionRepairService

    settings = MemorySettings.from_env()
    try:
        pinned = service.pinned_as_of(as_of)
        with Neo4jRepository(
            uri=snapshot_uri,
            database=settings.neo4j_database,
            user=settings.neo4j_user,
            password=settings.neo4j_password,
        ) as graph:
            adapter = build_graph_adapter(graph, settings)
            history = bool(getattr(settings, "personal_memory_scalar_history_enabled", False))
            fold = service.fold_settings(
                counting_enabled=adapter.counting_enabled,
                count_match=adapter.counting_match_enabled,
                scalar_history=history,
            )
            repairs = ViewProjectionRepairRepository(graph)
            scope_repo = EpisodeRepository(graph)
            snapshot = embeddings.snapshot_identity(
                graph,
                generation=exported.generation,
                dataset_sha256=exported.dataset_sha256,
                database=settings.neo4j_database,
            )
            _check_store(exported, snapshot, embeddings.ApplyRefused)
            if not apply_:
                report = service.dry_run(
                    repairs, scope_repo, snapshot=snapshot, namespaces=scope,
                    as_of=pinned, settings=fold,
                )
                typer.echo(json.dumps(report, indent=2))
                return 0
            store = (
                IngestApplyRunStore(db_path=journal_db) if journal_db else IngestApplyRunStore()
            )
            runner = ViewProjectionRepairService(
                repairs,
                scalar_rebuilder=adapter.scalar_state_service(scalar_history_enabled=history),
            )

            def progress(report) -> None:
                print(
                    f"ingest-apply: rebuilds {report.rebuilds}, complete {report.complete}, "
                    f"failed {report.failed}, lost {report.lost_claim}",
                    file=sys.stderr,
                    flush=True,
                )

            result = service.apply(
                repairs, scope_repo, store, runner,
                approval_sha256=str(approval_sha),
                snapshot=snapshot,
                namespaces=scope,
                as_of=pinned,
                settings=fold,
                max_rebuilds=int(max_rebuilds or 0),
                owner_token=f"ingest-apply:{uuid.uuid4().hex}",
                progress=progress,
            )
            typer.echo(json.dumps(result.as_dict(), indent=2))
            return 0 if result.state == "APPLIED" else 3
    except (embeddings.ApplyRefused, IngestApplyRunError) as refused:
        typer.echo(f"Refused: {refused}", err=True)
        return 2
    except (DriverError, Neo4jError, OSError) as error:
        typer.echo(_graph_error_message(error), err=True)
        return 1


def embedder_refusal(declared: str, expected: str, *, model: str, dimension: int) -> str | None:
    """Why the target's embeddings inputs do not approve this environment's embedder, if not."""
    if declared == expected:
        return None
    return (
        f"the target's embeddings inputs_sha256 is {declared}, but this environment's embedder "
        f"(model {model}, dimension {dimension}) is {expected}. Set the target's embeddings "
        "inputs_sha256 to that value to approve this embedder, or fix the embedder settings"
    )


def store_refusal(declared_store_id: str | None, observed_store_id: str) -> str | None:
    """Why the source manifest does not belong to the graph at the URI, if it does not."""
    if declared_store_id is None or declared_store_id == observed_store_id:
        return None
    return (
        f"the source manifest was exported from store {declared_store_id}, but the graph at "
        f"the URI is store {observed_store_id}"
    )


def _check_store(exported, snapshot: dict, refused: type[Exception]) -> None:
    reason = store_refusal(getattr(exported, "store_id", None), str(snapshot["store_id"]))
    if reason:
        raise refused(reason)


def _graph_error_message(error: Exception) -> str:
    from neo4j.exceptions import ServiceUnavailable

    if isinstance(error, (ServiceUnavailable, OSError)):
        return f"Could not reach the snapshot ({type(error).__name__})."
    # A query failed mid-run; the run was released and can be resumed.
    return f"Snapshot query failed ({type(error).__name__}); resume once it is fixed."


def _openai_embedder(settings, model: str):
    from menhir.infrastructure.embedding_dimensions import configured_embedding_dimension
    from menhir.services.ingest_apply import ApplyRefused
    from menhir.services.source_embedding_write import (
        fitted_batch_embedder,
        fitted_embedder,
        openai_embed_text,
        openai_embed_texts,
        resolve_openai_embedder,
    )

    try:
        client, embed_model = resolve_openai_embedder(settings)
    except RuntimeError as error:
        raise ApplyRefused(str(error)) from None
    if embed_model != model:
        raise ApplyRefused("the embed client resolved a different model than the listing")
    dimension = configured_embedding_dimension(embed_model)

    async def embed_text(text: str) -> list[float]:
        return await openai_embed_text(client, model=embed_model, text=text)

    async def embed_texts(texts: list[str]) -> list[list[float]]:
        return await openai_embed_texts(client, model=embed_model, texts=texts)

    return fitted_embedder(embed_text, dimension), fitted_batch_embedder(embed_texts, dimension)
