"""``menhir ingest-reextract``: re-extract READY episodes in place (#469), bench only.

Each episode's extraction is detached and extracted again on the same graph. Captured answers
come from the process telemetry DB (the sidecar), which also receives the new observations.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer

from menhir.cli.ingest_plan import require_direct_bolt_uri
from menhir.cli.ingest_replay import store_id
from menhir.infrastructure.graph_backend import build_graph_backend

_NOTE = (
    "in place: each episode's old extraction is removed before it is re-extracted; shared "
    "entities keep their wording"
)


def ingest_reextract(
    bolt: Annotated[str, typer.Argument(help="Direct Bolt URI of the graph to re-extract in place.")],
    namespace: Annotated[
        list[str], typer.Option("--namespace", help="Namespace in scope; repeat for more.")
    ],
    run_name: Annotated[str, typer.Option("--run-name", help="Names this run in its identity.")],
    max_spend: Annotated[
        float, typer.Option("--max-spend", help="Hard cap in USD for the whole run, resumes included.")
    ],
    run_db: Annotated[
        Path, typer.Option("--run-db", help="The run store: paid answers, spend and namespace state.")
    ],
    episode: Annotated[
        list[str] | None,
        typer.Option("--episode", help="Only this queue uuid; repeat for more."),
    ] = None,
    max_episodes: Annotated[
        int | None, typer.Option("--max-episodes", help="Stop planning after this many episodes.")
    ] = None,
    max_unknown: Annotated[
        int,
        typer.Option(
            "--max-unknown",
            help="Entities of unknown provenance an episode may touch and still be detached "
            "(they are left in place).",
        ),
    ] = 0,
    apply_: Annotated[bool, typer.Option("--apply", help="Write; otherwise a dry run.")] = False,
    approval_sha: Annotated[
        str | None, typer.Option(help="The SHA the dry run printed.")
    ] = None,
    offline_snapshot: Annotated[
        bool,
        typer.Option("--offline-snapshot", help="Attest that no Menhir runtime is attached."),
    ] = False,
    journal_db: Annotated[
        Path | None, typer.Option(help="Run journal and outcomes database (default: telemetry DB).")
    ] = None,
) -> None:
    """Re-extract READY episodes in place (#469, bench only): detach each episode's extraction and
    extract it again, reusing captured answers and paying only misses under the cap. The dry run
    prints the approval SHA and a cost estimate. Rerunning the same apply resumes a stopped run."""
    from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path

    require_direct_bolt_uri(bolt)
    if not math.isfinite(max_spend) or max_spend < 0:
        raise typer.BadParameter("--max-spend must be a finite, non-negative amount")
    if max_episodes is not None and max_episodes < 1:
        raise typer.BadParameter("--max-episodes must be at least 1")
    if max_unknown < 0:
        raise typer.BadParameter("--max-unknown must be non-negative")
    if not run_name.strip():
        raise typer.BadParameter("--run-name must not be empty")
    if apply_:
        missing = []
        if approval_sha is None:
            missing.append("--approval-sha")
        if not offline_snapshot:
            missing.append("--offline-snapshot")
        if missing:
            raise typer.BadParameter(f"--apply needs {', '.join(missing)}")
    sidecar = Path(default_telemetry_db_path())
    if Path(run_db).resolve() == sidecar.resolve():
        raise typer.BadParameter("--run-db is the sidecar; point it elsewhere")
    raise typer.Exit(_run(
        bolt, sorted(set(namespace)), run_name.strip(), max_spend, run_db, sorted(set(episode or [])),
        max_episodes, max_unknown, apply_, approval_sha, sidecar, journal_db,
    ))


def _build_identity(settings: Any, max_spend: float, max_unknown: int) -> dict[str, str]:
    from menhir.config.result_settings import result_settings_sha256
    from menhir.infrastructure.model_prices import PRICE_TABLE_VERSION
    from menhir.infrastructure.providers import ProviderConfig
    from menhir.services import graphiti_replay as svc

    configured_models = svc.configured_model_identities(settings)
    return {
        **svc.current_build(), "mode": "in_place",
        "max_spend_usd": f"{max_spend:.6f}",
        "settings_sha256": result_settings_sha256(settings),
        "price_table": PRICE_TABLE_VERSION,
        "chat_models": ",".join(sorted(configured_models)),
        "embedding_model": ProviderConfig.for_graphiti_embedder(settings).embed_model,
        "max_unknown": str(max_unknown),
    }


def _run_id(
    graph_store_id: str, scope: list[str], build: dict[str, str], run_name: str, episodes: list[str]
) -> str:
    from menhir.services import graphiti_replay as svc

    # The run id has no cap: a resume may raise it.
    return svc.approval_sha(
        store_id=graph_store_id, scope=scope, entries=[],
        build={
            **{k: v for k, v in build.items() if k != "max_spend_usd"},
            "run_name": run_name, "episodes": ",".join(episodes),
        },
        target_id=graph_store_id,
    )


def _plan(
    backend: Any, scope: list[str], run_id: str, graph_store_id: str, episodes: list[str],
    max_episodes: int | None,
) -> list[Any]:
    from menhir.services import graphiti_reextract as rx

    sources: list[Any] = []
    for ns in scope:
        sources.extend(rx.plan_sources(
            backend, ns, run_id, store_id=graph_store_id, only=set(episodes) if episodes else None
        ))
    if max_episodes is not None:
        sources = sources[:max_episodes]
    return sources


def _entries(sources: list[Any]) -> list[Any]:
    from menhir.services import graphiti_replay as svc

    return [
        svc.PlanEntry(
            s.namespace, s.queue_uuid, s.twin_uuid, int(s.seq or 0),
            s.twin_row.get("ingest_graphiti_observation_sha256"),
        )
        for s in sources
    ]


def _dry_run(
    settings: Any, sha: str, run_id: str, scope: list[str], build: dict[str, str],
    sources: list[Any], entries: list[Any], sidecar: Path,
) -> dict[str, Any]:
    from menhir.infrastructure.embedding_dimensions import configured_embedding_dimension
    from menhir.infrastructure.providers import ProviderConfig
    from menhir.services import graphiti_replay as svc

    embed_model = build["embedding_model"]
    dimensions = configured_embedding_dimension(embed_model)
    plan: dict[str, Any] = {
        "approval_sha": sha, "run_id": run_id, "episodes": len(entries),
        "namespaces": scope, "build": build,
        "estimate": svc.estimate_migration(
            sources, sidecar,
            chat_models={
                ProviderConfig.for_graphiti_llm(settings).chat_model,
                ProviderConfig.for_graphiti_reranker(settings).chat_model,
            },
            embedding_model=embed_model, embedding_dimensions=dimensions,
        ),
        "note": _NOTE,
    }
    return plan


def _apply(
    settings: Any, bolt: str, backend: Any, run_id: str, scope: list[str], build: dict[str, str],
    sources: list[Any], entries: list[Any], max_spend: float, max_unknown: int, run_db: Path,
    sidecar: Path, journal_db: Path | None,
) -> int:
    from menhir.infrastructure import graphiti_replay_outcomes as outcomes
    from menhir.infrastructure.embedding_dimensions import configured_embedding_dimension
    from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore
    from menhir.services import graphiti_reextract as rx
    from menhir.services import graphiti_replay as svc

    embed_model = build["embedding_model"]
    dimensions = configured_embedding_dimension(embed_model)
    configured_models = svc.configured_model_identities(settings)
    by_queue = {s.queue_uuid: s for s in sources}
    owner = f"ingest-reextract:{uuid.uuid4().hex}"
    journal = IngestApplyRunStore(db_path=journal_db) if journal_db else IngestApplyRunStore()
    journal.begin(
        manifest_sha256=run_id, snapshot_sha256=run_id, model="none",
        stage="graphiti_reextract", targets=[e.twin_uuid for e in entries],
        owner_token=owner,
    )
    from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

    artifacts = build_memory_services(
        dataclasses.replace(settings, neo4j_uri=bolt, graphiti_replay_capture=True)
    )
    worker = artifacts.ingest_service
    run = rx.open_in_place_run(
        run_id, PaidAnswerStore(run_db), scope, max_spend_usd=max_spend,
        settings_sha256=build["settings_sha256"], embedding_model=embed_model,
        embedding_dimensions=dimensions, model_identities=frozenset(configured_models),
    )

    async def run_episode(entry: svc.PlanEntry) -> svc.ReplayResult:
        return await rx.reextract_episode(
            by_queue[entry.queue_uuid], worker=worker, graph=worker.graph_adapter,
            source_sidecar=str(sidecar), run=run, run_id=run_id, max_unknown=max_unknown,
        )

    done_twins = {e.twin_uuid: e.queue_uuid for e in entries}

    def target_has_twin(twin: str) -> bool:
        return rx.reextract_done(backend, done_twins[twin], run_id)

    def record(entry: svc.PlanEntry, outcome: str, reason: str | None) -> None:
        outcomes.record_outcome(
            run_id=run_id, namespace=entry.namespace, queue_uuid=entry.queue_uuid,
            twin_uuid=entry.twin_uuid, seq=entry.seq, outcome=outcome, reason=reason,
            db_path=journal_db,
        )

    async def go() -> dict[str, Any]:
        await prepare_memory_runtime(artifacts, sync_edge_counts=False)
        return await svc.apply_replay(
            entries, run_episode=run_episode, target_has_twin=target_has_twin,
            record=record, heartbeat=lambda: journal.heartbeat(run_id, owner),
            semantic_digest_matches=lambda ns: False, migrate=True,
        )

    result = asyncio.run(go())
    result.pop("semantic_digest_equal", None)
    result["spent_usd"] = round(run.budget.spent_usd, 6)
    result["max_spend_usd"] = max_spend
    result["run_id"] = run_id
    applied = result["state"] == "APPLIED"
    if applied:
        run.store.drop_run_answers(run_id)
    journal.finish(run_id, owner, complete=applied)
    typer.echo(json.dumps(result, indent=2))
    return 0 if applied else 3


def _run(
    bolt: str, scope: list[str], run_name: str, max_spend: float, run_db: Path,
    episodes: list[str], max_episodes: int | None, max_unknown: int, apply_: bool,
    approval: str | None, sidecar: Path, journal_db: Path | None,
) -> int:
    from menhir.cli.ingest_apply import _graph_error_message
    from menhir.config import MemorySettings
    from menhir.infrastructure.graph_backend import graph_driver_errors, open_graph_store
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunError
    from menhir.services import graphiti_replay as svc

    settings = MemorySettings.from_env()
    try:
        with open_graph_store(settings, uri=bolt) as store:
            backend = build_graph_backend(store)
            graph_store_id = store_id(backend)
            build = _build_identity(settings, max_spend, max_unknown)
            run_id = _run_id(graph_store_id, scope, build, run_name, episodes)
            sources = _plan(backend, scope, run_id, graph_store_id, episodes, max_episodes)
            entries = _entries(sources)
            sha = svc.approval_sha(
                store_id=graph_store_id, scope=scope, entries=entries, build=build,
                target_id=graph_store_id,
            )
            if not apply_:
                plan = _dry_run(settings, sha, run_id, scope, build, sources, entries, sidecar)
                typer.echo(json.dumps(plan, indent=2))
                return 0
            if approval != sha:
                raise svc.ReplayRefused(
                    "the approval SHA does not match the plan (the source, scope, build or "
                    "target changed since the dry run)"
                )
            return _apply(
                settings, bolt, backend, run_id, scope, build, sources, entries, max_spend,
                max_unknown, run_db, sidecar, journal_db,
            )
    except (svc.ReplayRefused, IngestApplyRunError) as refused:
        typer.echo(f"Refused: {refused}", err=True)
        return 2
    except graph_driver_errors() as error:
        typer.echo(_graph_error_message(error), err=True)
        return 1
