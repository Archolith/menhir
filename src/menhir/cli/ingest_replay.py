"""``menhir ingest-replay`` and ``ingest-migrate``: run captured Graphiti episodes into an empty
target (#469).

Benchmark and offline use only. The source graph and its sidecar are read, never written. The
target must be empty. ``ingest-replay`` serves every model and embedding answer from the retained
observations under the capturing build. ``ingest-migrate`` runs the current build over them,
pays (under ``--max-spend``) for each request that no longer matches, and leaves a full snapshot.

Both commands accept a direct Bolt URI or an offline ``falkor:<absolute .rdb path>`` in either
graph position. An embedded target represents instants through microsecond precision: every
captured queue input and admitted turn is checked before the target is opened for writes, for a
paid migration exactly as for a provider-free replay.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Annotated, Any

import typer

from menhir.cli.ingest_plan import _invalid_manifest
from menhir.cli.replay_endpoint import parse_replay_endpoint, same_path
from menhir.infrastructure.falkor_write_log import LeftoverServerError, WriteLogError
from menhir.infrastructure.graph_backend import (
    GraphBackend,
    build_graph_backend,
    embedded_snapshot_sha256,
    persist_embedded_snapshot,
)

_ISO8601_INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

#: Queue-node bookkeeping that legitimately differs between source and target.
_VOLATILE = (
    "processing_", "reserved_twin_uuids", "publish_protocol", "retry_after", "lock_nonce",
    "ingest_graphiti_pending_capture_id", "ingest_graphiti_observation_store_id",
    "ingest_graphiti_replayed_from",
)
#: A migration compares output only: every receipt property (build, digests, lineage) is
#: provenance and a migration to another build changes it by design. A replay keeps comparing
#: them (``publish_seq``, ``requests_sha256`` and the digests must match the source).
_VOLATILE_MIGRATE = (*_VOLATILE, "ingest_graphiti_")


#: Written to Graphiti output nodes by a stage outside the Graphiti replay unit, so a replay into an
#: empty target cannot reproduce it. Each entry names its owner (ADR 0011: equivalence per stage).
_OTHER_STAGE_KEYS: dict[str, str] = {
    "scope": "lifecycle promotion (the bench promotes SESSION to PERSISTENT after the build)",
    "ingest_graphiti_source_revision_sha256": "source authorization compares the capture engine's queue fingerprint",
}


def semantic_digest(graph: Any, namespace: str, *, migrate: bool = False) -> str:
    """Digest of the Graphiti stage's output in one namespace (see ``semantic_rows``)."""
    import hashlib

    return hashlib.sha256(
        json.dumps(semantic_rows(graph, namespace, migrate=migrate), sort_keys=True).encode("utf-8")
    ).hexdigest()


def _is_graphiti_output(labels: list[str], node: dict[str, Any]) -> bool:
    """Entities and Graphiti's own episodes (the twins); Graphiti writes ``group_id`` on both.

    Queue nodes, ``TurnEvidence`` and other Menhir nodes are the replay's inputs or belong to other
    stages: the replay recreates only the queue nodes that reached Graphiti, with its own
    source-capture fields, and never the ones whose extraction was skipped.
    """
    return node.get("group_id") is not None and ("Entity" in labels or "Episodic" in labels)


def semantic_rows(graph: Any, namespace: str, *, migrate: bool = False) -> dict[str, list[str]]:
    """The sorted normalized node and edge lines ``semantic_digest`` hashes.

    Scope is the Graphiti replay unit (#469 hold-lift criterion 2): entity and twin nodes and the
    edges between them. uuids are compared directly; temporal values and the keys in
    ``_PRESENCE_ONLY_KEYS`` (clock stamps, conflict-flagger ids) only as null-ness, as in the
    candidate digest; ``_OTHER_STAGE_KEYS`` are left out.
    """
    from menhir.infrastructure.graphiti_candidate_capture import _PRESENCE_ONLY_KEYS

    backend = build_graph_backend(graph)
    volatile = _VOLATILE_MIGRATE if migrate else _VOLATILE

    def norm(value: Any, *, instant: bool = False) -> Any:
        if instant and isinstance(value, str) and _ISO8601_INSTANT_RE.match(value):
            return "<set>"
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (list, tuple)):
            return [norm(v) for v in value]
        return "<set>"  # a temporal or other driver type: only that it is set

    def props(item: Any) -> dict[str, Any]:
        return {
            k: (v is not None) if k in _PRESENCE_ONLY_KEYS else norm(
                v, instant=k in {"valid_at", "invalid_at", "reference_time", "last_traversed"}
            )
            for k, v in sorted(dict(item).items())
            if not k.startswith(volatile) and k != "queued_at" and k not in _OTHER_STAGE_KEYS
        }

    def edge_props(row: dict[str, Any]) -> dict[str, Any]:
        values = props(row["rel"])
        if row["type"] == "RELATES_TO":
            # FalkorDBLite returns finite edge scores with 15 significant digits.
            for key in ("similarity", "weight"):
                score = values.get(key)
                if isinstance(score, float):
                    values[key] = float(format(score, ".15g"))
        return values

    def node_props(row: dict[str, Any]) -> dict[str, Any]:
        values = props(row["node"])
        stored_labels = values.get("labels")
        # Neo4j may store the Graphiti labels as a redundant property; Falkor uses graph labels.
        if isinstance(stored_labels, list) and all(isinstance(label, str) for label in stored_labels):
            if set(stored_labels) == set(row["labels"]):
                values.pop("labels")
        return values

    nodes = [
        r for r in backend.replay_semantic_nodes(namespace)
        if _is_graphiti_output(r["labels"], dict(r["node"]))
    ]
    in_scope = {dict(r["node"]).get("uuid") for r in nodes} - {None}
    edges = [
        r for r in backend.replay_semantic_edges(namespace)
        if r["a"] in in_scope and r["b"] in in_scope
    ]
    return {
        "nodes": sorted(
            json.dumps([sorted(r["labels"]), node_props(r)], sort_keys=True, default=str)
            for r in nodes
        ),
        "edges": sorted(
            json.dumps([r["type"], r["a"], r["b"], edge_props(r)], sort_keys=True, default=str)
            for r in edges
        ),
    }


def refuse_sidecar_writes(
    sidecar: Path, journal_db: Path | None, run_db: Path | None = None
) -> None:
    """The replay worker writes telemetry (and a migration its observations) to the process DB,
    the journal to ``--journal-db`` and a migration's run store to ``--run-db``; none may be the
    source sidecar, which must stay byte-identical."""
    from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path

    source_side = Path(sidecar)
    for label, path in (
        ("the process telemetry DB", default_telemetry_db_path()),
        ("--journal-db", journal_db or default_telemetry_db_path()),
        *((("--run-db", run_db),) if run_db is not None else ()),
    ):
        if same_path(Path(path), source_side):
            raise typer.BadParameter(
                f"{label} is the source sidecar; point MENHIR_MCP_TELEMETRY_DB or --journal-db "
                "elsewhere"
            )


@dataclasses.dataclass(frozen=True)
class MigrateOptions:
    max_spend_usd: float
    run_db: Path
    #: SHA-256 of the exported snapshot manifest: the run's identity covers it, not the live
    #: episode list, so an erasure between a stop and its resume continues the same run.
    export_sha256: str = ""


def hard_erasures(sidecar: Path, namespace: str) -> int:
    """Committed explicit erasures of ``namespace`` in the source sidecar (read-only).

    A committed row whose ``request_json`` is not a JSON object (invalid JSON, another type) is a
    possible erase of the asked namespace: the ``CASE`` keeps ``json_type`` and ``json_extract``
    off such a row, so one malformed row cannot hide the others. Only the absence of the journal
    table means nothing was erased through it; any other ``OperationalError`` propagates.
    """
    import sqlite3

    source = Path(sidecar)
    if not source.exists():  # no sidecar, no journal
        return 0
    uri = f"file:{source.resolve().as_posix()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as conn:
            row = conn.execute(
                "SELECT count(*) FROM graph_operations WHERE operation_kind = 'EXPLICIT_ERASURE' "
                "AND state = 'COMMITTED' AND CASE"
                " WHEN json_valid(request_json) IS NOT 1 THEN 1"
                " WHEN json_type(request_json) <> 'object' THEN 1"
                " WHEN json_extract(request_json, '$.caller_namespace') = ? THEN 1"
                " ELSE 0 END",
                (namespace,),
            ).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():  # no journal table
            return 0
        raise
    return int(row[0])


def store_id(backend: GraphBackend) -> str:
    identity = backend.snapshot_store_identity()
    if identity is None:
        return "unknown"
    return f"{identity[0]}@{identity[1]}"


def _check_embedded_endpoints(
    source_bolt: str, target_bolt: str, offline_snapshot: bool,
    others: tuple[Path | None, ...], offline_message: str, collision_message: str,
) -> None:
    """Require the offline attestation and distinct files for any embedded endpoint."""
    embedded_paths = [
        endpoint.embedded_path
        for endpoint in (parse_replay_endpoint(source_bolt), parse_replay_endpoint(target_bolt))
        if endpoint.embedded_path is not None
    ]
    if not embedded_paths:
        return
    if not offline_snapshot:
        raise typer.BadParameter(offline_message)
    from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path

    for path in embedded_paths:
        for other in (*others, default_telemetry_db_path()):
            if other is not None and same_path(path, other):
                raise typer.BadParameter(collision_message)


def _load_scoped_snapshot(source: Path, namespace: list[str]) -> tuple[Any, list[str]]:
    """Load the exported snapshot and validate the requested namespaces against its scope."""
    from menhir.domain.ingest_manifest import Snapshot, load_snapshot

    try:
        exported = load_snapshot(source)
    except (OSError, ValueError, RecursionError) as error:
        _invalid_manifest("source", error)
    if not isinstance(exported, Snapshot):
        raise typer.BadParameter("a legacy inventory has no snapshot identity", param_hint="source")
    scope = sorted(set(namespace))
    if not scope or not set(scope) <= set(exported.namespaces):
        raise typer.BadParameter("every --namespace must be in the snapshot's scope")
    return exported, scope


def ingest_replay(
    source: Annotated[Path, typer.Argument(help="Exported source snapshot manifest.")],
    source_bolt: Annotated[str, typer.Argument(help="Source Bolt URI or falkor:<absolute .rdb path>.")],
    target_bolt: Annotated[str, typer.Argument(help="Target Bolt URI or falkor:<absolute .rdb path>.")],
    namespace: Annotated[
        list[str], typer.Option("--namespace", help="Namespace in scope; repeat for more.")
    ],
    apply_: Annotated[bool, typer.Option("--apply", help="Write; otherwise a dry run.")] = False,
    approval_sha: Annotated[
        str | None, typer.Option(help="The SHA the dry run printed.")
    ] = None,
    offline_snapshot: Annotated[
        bool,
        typer.Option("--offline-snapshot", help="Attest that no Menhir runtime is attached."),
    ] = False,
    sidecar: Annotated[
        Path | None, typer.Option(help="The SOURCE sidecar holding the observations.")
    ] = None,
    journal_db: Annotated[
        Path | None, typer.Option(help="Run journal and outcomes database (default: telemetry DB).")
    ] = None,
) -> None:
    """Replay each captured episode in publish order; APPLIED only if every one is unchanged."""
    _check_embedded_endpoints(
        source_bolt, target_bolt, offline_snapshot, (source, sidecar, journal_db),
        "embedded replay requires --offline-snapshot for planning and apply",
        "an RDB cannot also be the manifest, sidecar, or journal",
    )
    exported, scope = _load_scoped_snapshot(source, namespace)
    if apply_:
        missing = [
            flag for flag, value in (
                ("--approval-sha", approval_sha), ("--offline-snapshot", offline_snapshot or None),
                ("--sidecar", sidecar),
            ) if value is None
        ]
        if missing:
            raise typer.BadParameter(f"--apply needs {', '.join(missing)}")
        refuse_sidecar_writes(sidecar, journal_db)  # type: ignore[arg-type]
    raise typer.Exit(
        _run(exported, source_bolt, target_bolt, scope, apply_, approval_sha, sidecar, journal_db)
    )


def _run(
    exported: Any, source_bolt: str, target_bolt: str, scope: list[str], apply_: bool,
    approval: str | None, sidecar: Path | None, journal_db: Path | None,
    migrate: MigrateOptions | None = None,
) -> int:
    from menhir.cli.ingest_apply import _check_store, _graph_error_message
    from menhir.config import MemorySettings
    from menhir.infrastructure import graphiti_replay_outcomes as outcomes
    from menhir.infrastructure.graph_backend import graph_driver_errors
    from menhir.infrastructure.ingest_apply_runs import IngestApplyRunError, IngestApplyRunStore
    from menhir.services import graphiti_replay as svc
    from menhir.services import ingest_apply as ia

    settings = MemorySettings.from_env()

    source_endpoint = parse_replay_endpoint(source_bolt)
    target_endpoint = parse_replay_endpoint(target_bolt)
    try:
        source_endpoint.reject_same_file(target_endpoint)
        with ExitStack() as stores:
            source_store = stores.enter_context(source_endpoint.open_store(settings, read_only=True))
            target_preview = stores.enter_context(ExitStack())
            target_store = target_preview.enter_context(target_endpoint.open_store(settings, read_only=True))
            src = build_graph_backend(source_store)
            tgt = build_graph_backend(target_store)
            snapshot = ia.snapshot_identity(
                src, generation=exported.generation, dataset_sha256=exported.dataset_sha256,
                database=settings.neo4j_database,
            )
            if source_endpoint.embedded_path is not None and not exported.store_id:
                raise svc.ReplayRefused("the embedded source manifest must declare its Falkor store identity")
            _check_store(exported, snapshot, ia.ApplyRefused)
            configured_models = svc.configured_model_identities(settings)
            sources: dict[str, svc.SourceEpisode] = {}
            entries: list[svc.PlanEntry] = []
            for ns in scope:
                rows = src.replay_published_sources(ns)
                twin_rows = [dict(r["twin"]) for r in rows]
                svc.refuse_reference_source(twin_rows)
                if migrate is None:  # a migration pays for a model change instead
                    svc.refuse_model_mismatch(twin_rows, configured_models)
                erased = src.count_replay_erased_twins(ns)
                # A hard erasure deletes the twin and leaves no graph marker; its committed
                # journal op in the source sidecar explains the gap instead.
                erased += hard_erasures(sidecar, ns) if sidecar is not None else 0
                seqs = [int(dict(r["twin"])["ingest_graphiti_publish_seq"]) for r in rows]
                gaps = svc.check_gaps(seqs, set())
                if len(gaps) > erased:
                    raise svc.ReplayRefused(
                        f"namespace {ns}: unexplained publish_seq gaps {gaps[:10]} "
                        f"({erased} erased twin(s) can explain at most that many)"
                    )
                for r in rows:
                    twin, queue = dict(r["twin"]), dict(r["queue"] or {})
                    if not queue:
                        continue
                    turns = src.replay_admitted_turns(queue["uuid"])
                    row = {**twin, "namespace": ns, "episode_id": queue["uuid"]}
                    ep = svc.SourceEpisode(
                        namespace=ns, queue_uuid=queue["uuid"], twin_uuid=twin["uuid"], queue=queue,
                        twin_row=row, store_id=str(snapshot["store_id"]),
                        seq=int(twin["ingest_graphiti_publish_seq"]),
                        turn_evidence=turns,
                        access=svc.source_access_probe(src, queue["uuid"], twin["uuid"]),
                    )
                    sources[ep.queue_uuid] = ep
                    entries.append(svc.PlanEntry(
                        ns, ep.queue_uuid, ep.twin_uuid, int(ep.seq or 0),
                        twin.get("ingest_graphiti_observation_sha256"),
                    ))
            target_empty = tgt.replay_target_is_empty()
            target_id = store_id(tgt)
            if target_id == store_id(src):
                raise svc.ReplayRefused("the target is the source graph")
            build = svc.current_build()
            if source_endpoint.embedded_path is not None:
                build["source_rdb_sha256"] = embedded_snapshot_sha256(source_store)
            if target_endpoint.embedded_path is not None:
                # A paid migration seeds the same captured inputs as a replay: preflight every
                # episode against the target's instant contract before any write or paid call.
                for episode in sources.values():
                    try:
                        svc.prepare_seed(tgt, episode)
                    except ValueError as error:
                        raise svc.ReplayRefused(
                            f"episode {episode.queue_uuid} cannot be represented in the embedded target: {error}"
                        ) from error
            if migrate is not None:
                from menhir.config.result_settings import result_settings_sha256
                from menhir.infrastructure.embedding_dimensions import (
                    configured_embedding_dimension,
                )
                from menhir.infrastructure.model_prices import PRICE_TABLE_VERSION
                from menhir.infrastructure.providers import ProviderConfig

                # The models are in the approval: a model change is a new approval and run.
                build = {
                    **build, "mode": "migrate", "max_spend_usd": f"{migrate.max_spend_usd:.6f}",
                    "settings_sha256": result_settings_sha256(settings),
                    "price_table": PRICE_TABLE_VERSION,
                    "chat_models": ",".join(sorted(configured_models)),
                    "embedding_model": ProviderConfig.for_graphiti_embedder(settings).embed_model,
                }
            sha = svc.approval_sha(
                store_id=str(snapshot["store_id"]), scope=scope, entries=entries,
                build=build, target_id=target_id,
            )
            run_id = sha
            if migrate is not None:
                # One run whatever its cap: the lease, the journal and the run store all use the
                # cap-free id, so two applies with different caps cannot run side by side, and a
                # resume with a higher cap continues the same run.
                run_id = svc.approval_sha(
                    store_id=str(snapshot["store_id"]), scope=scope, entries=[],
                    build={
                        **{k: v for k, v in build.items() if k != "max_spend_usd"},
                        "export_sha256": migrate.export_sha256,
                    },
                    target_id=target_id,
                )
            db = journal_db
            journal = IngestApplyRunStore(db_path=db) if db else IngestApplyRunStore()
            # A non-empty target is a resume only for a migration whose run (cap-free id) the
            # journal already holds: it may be re-approved with another cap.
            resume = not target_empty and migrate is not None and journal.get(run_id) is not None
            if not target_empty and not apply_ and not resume:
                raise svc.ReplayRefused("the target is not empty")
            if not apply_:
                plan: dict[str, Any] = {
                    "approval_sha": sha, "episodes": len(entries), "namespaces": scope,
                    "target_id": target_id, "build": build,
                }
                if resume:
                    plan["resume"] = run_id
                if migrate is not None and sidecar is not None:
                    ordered = [sources[e.queue_uuid] for e in entries]
                    plan["estimate"] = svc.estimate_migration(
                        ordered, sidecar,
                        chat_models={
                            ProviderConfig.for_graphiti_llm(settings).chat_model,
                            ProviderConfig.for_graphiti_reranker(settings).chat_model,
                        },
                        embedding_model=build["embedding_model"],
                        embedding_dimensions=configured_embedding_dimension(build["embedding_model"]),
                    )
                typer.echo(json.dumps(plan, indent=2))
                return 0
            if approval != sha:
                raise svc.ReplayRefused(
                    "the approval SHA does not match the plan (the source, scope, build or "
                    "target changed since the dry run)"
                )
            if target_endpoint.embedded_path is not None:
                target_preview.close()
                target_store = stores.enter_context(target_endpoint.open_store(settings, read_only=False))
                tgt = build_graph_backend(target_store)
                if store_id(tgt) != target_id or tgt.replay_target_is_empty() != target_empty:
                    raise svc.ReplayRefused("the embedded target changed while opening it for apply")
            owner = f"ingest-replay:{uuid.uuid4().hex}"
            claimed = journal.begin(
                manifest_sha256=run_id, snapshot_sha256=run_id, model="none",
                stage="graphiti_migrate" if migrate is not None else "graphiti_verify",
                targets=[e.twin_uuid for e in entries], owner_token=owner,
                resume_only=not target_empty,
            )
            if claimed["state"] == "APPLIED":
                raise svc.ReplayRefused("this run is already applied")
            try:
                replay_settings = dataclasses.replace(
                    settings,
                    neo4j_uri=target_bolt if target_endpoint.embedded_path is None else settings.neo4j_uri,
                    graphiti_replay_capture=True,
                )
                from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

                run: svc.MigrationRun | None = None
                if migrate is not None:
                    from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore

                    embed_model = build["embedding_model"]
                    run = svc.MigrationRun.open(
                        run_id, PaidAnswerStore(migrate.run_db),
                        max_spend_usd=migrate.max_spend_usd,
                        settings_sha256=build["settings_sha256"], embedding_model=embed_model,
                        embedding_dimensions=configured_embedding_dimension(embed_model),
                        model_identities=frozenset(configured_models),
                    )

                async def run_episode(entry: svc.PlanEntry, worker: Any) -> svc.ReplayResult:
                    if run is not None:
                        return await svc.migrate_episode(
                            sources[entry.queue_uuid], worker=worker,
                            target_graph=worker.graph_adapter, source_sidecar=str(sidecar), run=run,
                        )
                    return await svc.replay_episode(
                        sources[entry.queue_uuid], worker=worker, target_graph=worker.graph_adapter,
                        source_sidecar=str(sidecar),
                    )

                def record(entry: svc.PlanEntry, outcome: str, reason: str | None) -> None:
                    outcomes.record_outcome(
                        run_id=run_id, namespace=entry.namespace, queue_uuid=entry.queue_uuid,
                        twin_uuid=entry.twin_uuid, seq=entry.seq, outcome=outcome, reason=reason,
                        db_path=db,
                    )

                def has_twin(twin_uuid: str) -> bool:
                    return tgt.replay_target_has_twin(twin_uuid, migrated=migrate is not None)

                async def go() -> dict[str, Any]:
                    artifacts = build_memory_services(replay_settings, graph_repository=target_store)
                    worker = artifacts.ingest_service
                    failed = False
                    try:
                        await prepare_memory_runtime(artifacts, schema_only=True)
                        return await svc.apply_replay(
                            entries, run_episode=lambda entry: run_episode(entry, worker),
                            target_has_twin=has_twin, record=record,
                            heartbeat=lambda: journal.heartbeat(run_id, owner),
                            semantic_digest_matches=lambda ns: semantic_digest(src, ns, migrate=run is not None)
                            == semantic_digest(tgt, ns, migrate=run is not None),
                            migrate=run is not None,
                        )
                    except BaseException:
                        failed = True
                        raise
                    finally:
                        try:
                            try:
                                await worker.shutdown()
                            finally:
                                await artifacts.graphiti_client.close()
                        except Exception:
                            if not failed:
                                raise
                            logging.getLogger(__name__).warning(
                                "Could not close the replay runtime after failure", exc_info=True
                            )

                result = asyncio.run(go())
                if run is not None and migrate is not None:
                    result["spent_usd"] = round(run.budget.spent_usd, 6)
                    result["max_spend_usd"] = migrate.max_spend_usd
                    result["left_source_identical"] = dict(run.left)
                    result["verbatim_carried"] = {
                        ns: svc.carry_verbatim(src, tgt, ns)
                        for ns in sorted({e.namespace for e in entries})
                    }
                    if result["state"] == "APPLIED":
                        run.store.drop_run_answers(run.run_id)
                if target_endpoint.embedded_path is not None:
                    persist_embedded_snapshot(target_store)
                journal.finish(run_id, owner, complete=result["state"] == "APPLIED")
            except BaseException:
                ia.release_on_error(journal, run_id, owner)
                raise
            typer.echo(json.dumps(result, indent=2))
            return 0 if result["state"] == "APPLIED" else 3
    except (svc.ReplayRefused, ia.ApplyRefused, IngestApplyRunError) as refused:
        typer.echo(f"Refused: {refused}", err=True)
        return 2
    except (ImportError, ValueError, LeftoverServerError, WriteLogError) as error:
        if source_endpoint.embedded_path is None and target_endpoint.embedded_path is None:
            raise
        detail = "install FalkorDBLite to use embedded endpoints" if isinstance(error, ImportError) else str(error)
        typer.echo(f"Refused: {detail}", err=True)
        return 2
    except graph_driver_errors() as error:
        typer.echo(_graph_error_message(error), err=True)
        return 1


def ingest_migrate(
    source: Annotated[Path, typer.Argument(help="Exported source snapshot manifest.")],
    source_bolt: Annotated[str, typer.Argument(help="Source Bolt URI or falkor:<absolute .rdb path>.")],
    target_bolt: Annotated[str, typer.Argument(help="Target Bolt URI or falkor:<absolute .rdb path> (empty).")],
    namespace: Annotated[
        list[str], typer.Option("--namespace", help="Namespace in scope; repeat for more.")
    ],
    max_spend: Annotated[
        float, typer.Option("--max-spend", help="Hard cap in USD for the whole run, resumes included.")
    ],
    sidecar: Annotated[
        Path, typer.Option(help="The SOURCE sidecar holding the observations.")
    ],
    run_db: Annotated[
        Path, typer.Option(help="The run store: paid answers, spend and namespace state.")
    ],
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
    """Migrate captured episodes to the current build in publish order, paying only for what
    changed. The dry run prints the approval SHA and a cost estimate. Rerunning the same apply
    resumes a stopped run. Either graph may be an offline falkor:<absolute .rdb path>; an
    embedded target preflights every captured timestamp before it is opened for writes."""
    _check_embedded_endpoints(
        source_bolt, target_bolt, offline_snapshot, (source, sidecar, journal_db, run_db),
        "embedded migration requires --offline-snapshot for planning and apply",
        "an RDB cannot also be the manifest, sidecar, journal, or run store",
    )
    import math

    if not math.isfinite(max_spend) or max_spend < 0:
        raise typer.BadParameter("--max-spend must be a finite, non-negative amount")
    exported, scope = _load_scoped_snapshot(source, namespace)
    if apply_:
        missing = [
            flag for flag, value in (
                ("--approval-sha", approval_sha), ("--offline-snapshot", offline_snapshot or None),
            ) if value is None
        ]
        if missing:
            raise typer.BadParameter(f"--apply needs {', '.join(missing)}")
    refuse_sidecar_writes(sidecar, journal_db, run_db)
    import hashlib

    raise typer.Exit(_run(
        exported, source_bolt, target_bolt, scope, apply_, approval_sha, sidecar, journal_db,
        migrate=MigrateOptions(
            max_spend_usd=max_spend, run_db=run_db,
            export_sha256=hashlib.sha256(Path(source).read_bytes()).hexdigest(),
        ),
    ))
