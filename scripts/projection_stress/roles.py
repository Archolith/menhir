"""Process roles for the projection stress harness: writer, host and sampler.

Each role runs in its own process, talks to Neo4j on its own driver, reads the run's
``control.json`` for live changes (stop flags, chaos, the fleet's current version) and writes
JSON lines under the run directory. The orchestrator in ``run.py`` starts, kills and restarts them.
"""

from __future__ import annotations

import json
import os
import random
import time
from functools import partial
from pathlib import Path
from typing import Any


def _connect(db: dict[str, str]) -> Any:
    from menhir.infrastructure.neo4j import Neo4jRepository

    return Neo4jRepository(uri=db["uri"], user=db["user"], password=db["password"], database=db["database"])


class _Control:
    """The run's control file, re-read at most every ``every_s`` seconds."""

    def __init__(self, run_dir: Path, every_s: float = 0.5) -> None:
        self._path = run_dir / "control.json"
        self._every_s = every_s
        self._read_at = 0.0
        self._mtime = 0.0
        self.state: dict[str, Any] = {}
        self.refresh(force=True)

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and now - self._read_at < self._every_s:
            return self.state
        self._read_at = now
        try:
            mtime = self._path.stat().st_mtime
            if force or mtime != self._mtime:
                self.state = json.loads(self._path.read_text(encoding="utf-8"))
                self._mtime = mtime
        except (OSError, ValueError):
            pass  # mid-write: keep the last good state
        return self.state


class _Log:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("a", encoding="utf-8", buffering=1)

    def write(self, **event: Any) -> None:
        event.setdefault("t", time.time())
        self._file.write(json.dumps(event, default=str) + "\n")

    def close(self) -> None:
        self._file.close()


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 2)

    return {"n": len(ordered), "p50": at(0.50), "p95": at(0.95), "p99": at(0.99), "max": round(ordered[-1], 2)}


# ---------------------------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------------------------


def writer(writer_id: int, run_dir: str, db: dict[str, str], accounts: list[list[str]], skew: float, seed: int) -> None:
    """Post ledger entries as fast as Neo4j accepts them, following the fleet's version."""
    from menhir.domain.projection_lifecycle import (
        StaleProjectionDefinitionError,
        StaleProjectionWorkError,
    )
    from menhir.infrastructure.projection_lifecycle_repository import (
        ProjectionLifecycleRepository,
    )
    from scripts.projection_stress.ledger import Entry, post_entry

    rng = random.Random(seed)
    root = Path(run_dir)
    control = _Control(root)
    events = _Log(root / "events" / f"writer-{writer_id}-{os.getpid()}.jsonl")
    acked = _Log(root / "acked" / f"writer-{writer_id}-{os.getpid()}.jsonl")
    weights = [1.0 / (rank + 1) ** skew for rank in range(len(accounts))]
    version = int(control.state.get("fleet_version", 1))
    counts = {"acked": 0, "refused_version": 0, "refused_held": 0, "errors": 0, "upgrades": 0}
    blocked_accounts: dict[str, int] = {}
    latencies: list[float] = []
    error_samples: list[str] = []
    graph = _connect(db)
    queue = ProjectionLifecycleRepository(graph)
    n = 0
    last_report = time.monotonic()
    try:
        while True:
            state = control.refresh()
            if state.get("stop_writers") or state.get("stop_all"):
                break
            if state.get("pause_writers"):
                time.sleep(0.1)
                continue
            closed = set(state.get("closed_accounts", ()))
            namespace, account = rng.choices(accounts, weights)[0]
            if f"{namespace}/{account}" in closed:
                continue
            n += 1
            kind = rng.choices(("credit", "debit", "fee"), (70, 25, 5))[0]
            entry = Entry(f"w{writer_id}-{os.getpid()}-{n}", time.time_ns(), kind, rng.randint(1, 1000))
            started = time.perf_counter()
            try:
                graph.execute_write(partial(post_entry, queue=queue, version=version, namespace=namespace,
                                            account=account, entry=entry))
            except StaleProjectionDefinitionError:
                counts["refused_version"] += 1
                fleet = int(control.refresh(force=True).get("fleet_version", version))
                if fleet > version:
                    events.write(event="writer_upgraded", writer=writer_id, from_version=version, to_version=fleet)
                    version = fleet
                    counts["upgrades"] += 1
                else:
                    time.sleep(0.05)
            except StaleProjectionWorkError:
                counts["refused_held"] += 1
                key = f"{namespace}/{account}"
                blocked_accounts[key] = blocked_accounts.get(key, 0) + 1
            except Exception as exc:  # noqa: BLE001 -- counted and sampled for the report
                counts["errors"] += 1
                if len(error_samples) < 5:
                    error_samples.append(f"{type(exc).__name__}: {exc}"[:300])
            else:
                latencies.append((time.perf_counter() - started) * 1000)
                counts["acked"] += 1
                acked.write(id=entry.entry_id, ns=namespace, account=account, kind=kind,
                            amount=entry.amount, seq=entry.seq, version=version)
            if time.monotonic() - last_report >= 2.0:
                events.write(event="writer_stats", writer=writer_id, version=version, **counts)
                last_report = time.monotonic()
    finally:
        events.write(event="writer_done", writer=writer_id, version=version, **counts,
                     latency_ms=_percentiles(latencies), blocked_accounts=blocked_accounts,
                     error_samples=error_samples)
        graph.close()
        events.close()
        acked.close()


# ---------------------------------------------------------------------------------------------
# Host
# ---------------------------------------------------------------------------------------------


def _policy(name: str):
    """Retained-work policies by name; built in the child so nothing needs pickling."""
    if name == "none":
        return None

    def ledger_policy(token):
        account = token.target.subject_id
        if account.endswith("7"):
            return None  # held for an operator
        if account.endswith("3") and token.target.namespace.endswith("0"):
            return "retire"
        if account.endswith("9"):
            return ["migrate"]  # an author bug: the wrong type, counted as failed (fixed in #1141)
        return "migrate"

    return {"ledger": ledger_policy}[name]


def host(host_id: str, run_dir: str, db: dict[str, str], version: int, prepare: bool, policy: str) -> None:
    """Drain the ledger like a scheduler lane at ``version``, racing every other host.

    Hosts share no lease: each one reads the same pending list and commits through the
    repository's fence, as separate Menhir processes on separate machines would.
    """
    from menhir.domain.projection_lifecycle import (
        ProjectionWorkAlreadyCompletedError,
        StaleProjectionDefinitionError,
        StaleProjectionWorkError,
    )
    from menhir.extensions import RuntimeExtensions
    from menhir.infrastructure.projection_lifecycle_repository import (
        ProjectionLifecycleRepository,
    )
    from menhir.services.projection_reconciliation import ProjectionReconciler
    from menhir.services.projection_upgrade import (
        RUNNING,
        RetainedWorkResolver,
        publish_projection_definitions,
    )
    from scripts.projection_stress import ledger

    root = Path(run_dir)
    control = _Control(root)
    events = _Log(root / "events" / f"host-{host_id}-{os.getpid()}.jsonl")
    graph = _connect(db)
    queue = ProjectionLifecycleRepository(graph)
    registry = RuntimeExtensions((ledger.extension(version, on_retained_work=_policy(policy)),))
    (registration,) = registry.projection_workers()
    counts = {"applied": 0, "superseded": 0, "outdated": 0, "chaos_failed": 0, "poison_failed": 0, "errors": 0, "polls": 0}
    failures_by_key: dict[str, int] = {}
    latencies: list[float] = []
    error_samples: list[str] = []
    events.write(event="host_started", host=host_id, version=version, prepare=prepare)
    resolver = None
    prepare_started = time.perf_counter()

    def record(report) -> None:
        queue.record_preparation_report(report.as_dict(), host=host_id)

    def stopping() -> bool:
        state = control.refresh()
        return bool(state.get("stop_all")) or host_id in state.get("stop_hosts", ())

    try:
        if prepare:
            # As the runtime does since #1145: publish before the lane, then run the retained-work
            # pass in slices between drain polls, recording each report for `projections list`.
            try:
                (published,) = publish_projection_definitions(queue, (registration,))
                record(published)
            except Exception as exc:  # noqa: BLE001 -- a failed start is a result
                events.write(event="host_prepare_failed", host=host_id, version=version,
                             seconds=round(time.perf_counter() - prepare_started, 3),
                             error=f"{type(exc).__name__}: {exc}")
                return
            if published.state == RUNNING:
                resolver = RetainedWorkResolver(queue, registration, published=published, on_progress=record)
            else:
                events.write(event="host_prepared", host=host_id, version=version,
                             seconds=round(time.perf_counter() - prepare_started, 3), report=published.as_dict())
        worker = ProjectionReconciler(queue, registration.definition, materializer=registration.materializer)
        last_report = time.monotonic()
        while True:
            state = control.refresh()
            if state.get("stop_all") or host_id in state.get("stop_hosts", ()):
                break
            ledger.CHAOS.update(state.get("chaos", {}))
            counts["polls"] += 1
            if resolver is not None and not resolver.done:
                report = resolver.run(should_stop=stopping, budget_s=1.0)
                if resolver.done:
                    events.write(event="host_prepared", host=host_id, version=version,
                                 seconds=round(time.perf_counter() - prepare_started, 3), report=report.as_dict())
            tokens = worker.pending_tokens(limit=25)
            if not tokens:
                time.sleep(0.1)
            for token in tokens:
                started = time.perf_counter()
                try:
                    worker.commit_tokens((token,), operation_id=f"stress-host-{host_id}")
                except (ProjectionWorkAlreadyCompletedError, StaleProjectionWorkError):
                    counts["superseded"] += 1
                except StaleProjectionDefinitionError:
                    counts["outdated"] += 1
                    time.sleep(0.5)  # a real lane retries on its next tick
                    break
                except ledger.ChaosFailure:
                    counts["chaos_failed"] += 1
                except ledger.PoisonEntry:
                    counts["poison_failed"] += 1
                    failures_by_key[token.work_key] = failures_by_key.get(token.work_key, 0) + 1
                except Exception as exc:  # noqa: BLE001 -- counted and sampled for the report
                    counts["errors"] += 1
                    if len(error_samples) < 5:
                        error_samples.append(f"{type(exc).__name__}: {exc}"[:300])
                else:
                    counts["applied"] += 1
                    latencies.append((time.perf_counter() - started) * 1000)
            if time.monotonic() - last_report >= 2.0:
                events.write(event="host_stats", host=host_id, version=version, **counts)
                last_report = time.monotonic()
    finally:
        if resolver is not None and not resolver.done:
            events.write(event="host_prepared", host=host_id, version=version,
                         seconds=round(time.perf_counter() - prepare_started, 3), report=resolver.report.as_dict())
        events.write(event="host_done", host=host_id, version=version, **counts,
                     commit_ms=_percentiles(latencies), poison_retries=failures_by_key,
                     error_samples=error_samples)
        graph.close()
        events.close()


# ---------------------------------------------------------------------------------------------
# Sampler
# ---------------------------------------------------------------------------------------------

_SAMPLE = """
MATCH (w:ProjectionWorkState {definition_id:$definition_id})
WITH w, w.generation > coalesce(w.applied_generation, 0) AS dirty,
     coalesce(w.review_generation = w.generation AND w.review_definition_version = w.definition_version, false) AS held,
     coalesce(w.quarantine_generation = w.generation, false) AS quarantined
RETURN datetime().epochMillis AS now,
       count(w) AS targets,
       sum(CASE WHEN dirty AND NOT held AND NOT quarantined THEN 1 ELSE 0 END) AS pending,
       sum(CASE WHEN dirty AND held THEN 1 ELSE 0 END) AS held,
       sum(CASE WHEN dirty AND quarantined THEN 1 ELSE 0 END) AS quarantined,
       min(CASE WHEN dirty AND NOT held AND NOT quarantined AND NOT w.work_key IN $ignore
                THEN w.dirty_at.epochMillis END) AS oldest_pending,
       collect(DISTINCT w.definition_version) AS versions
"""


def sampler(run_dir: str, db: dict[str, str]) -> None:
    """Once a second: queue depth, held, quarantined and the age of the oldest pending work."""
    from scripts.projection_stress.ledger import DEFINITION_ID, ENTRY_LABEL

    root = Path(run_dir)
    control = _Control(root)
    log = _Log(root / "samples.jsonl")
    graph = _connect(db)
    try:
        while not control.refresh().get("stop_all"):
            started = time.monotonic()
            try:
                (row,) = graph.execute(_SAMPLE, {
                    "definition_id": DEFINITION_ID, "ignore": control.state.get("lag_ignore_keys", []),
                })
                (entries,) = graph.execute(f"MATCH (e:{ENTRY_LABEL}) RETURN count(e) AS n")
                (current,) = graph.execute(
                    "OPTIONAL MATCH (d:ProjectionDefinitionState {definition_id:$id}) RETURN d.current_version AS v",
                    {"id": DEFINITION_ID},
                )
                oldest = row["oldest_pending"]
                log.write(
                    phase=control.state.get("phase"), targets=row["targets"], pending=row["pending"],
                    held=row["held"], quarantined=row["quarantined"], entries=entries["n"],
                    current_version=current["v"],
                    oldest_pending_ms=(row["now"] - oldest) if oldest is not None else 0,
                )
            except Exception as exc:  # noqa: BLE001 -- the sampler must outlive a bad second
                log.write(error=f"{type(exc).__name__}: {exc}"[:300])
            time.sleep(max(0.0, 1.0 - (time.monotonic() - started)))
    finally:
        graph.close()
        log.close()
