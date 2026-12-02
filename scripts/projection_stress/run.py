"""Projection extension stress harness (#725): push the extension runtime until something gives.

Runs against a DISPOSABLE Neo4j that it wipes. Phases:

1. warmup   writers post ledger entries; v1 hosts race to materialize them (no shared lease)
2. chaos    hosts are killed and restarted; materializers fail and stall at random; one
            account gets a poison entry its fold can never accept
3. upgrade  a rolling v1 -> v2 deploy under traffic: most v1 hosts stop, one straggles on,
            v2 hosts all run startup preparation at once with a retained-work policy, and
            writers keep posting at v1 until the fleet moves
4. operator the real ``menhir projections`` CLI lists held work and migrates, retires
            (dry run, then --apply) or leaves it, including refusals it must give
5. drain    writers stop; hosts drain until only intentionally stuck work is left
6. backlog  a separate definition with a large retained backlog: startup preparation is timed
            with no policy and with one, and a malformed retained row is planted
7. verify   every acknowledged write exists and nothing else does; every converged account's
            View equals the fold of its entries at its version, exactly

Writes ``report.md`` and ``report.json`` in the run directory, ending with the gaps the run hit.

    python scripts/projection_stress/run.py --uri bolt://127.0.0.1:17726 --password testpassword --profile smoke
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import random
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "src", ROOT):  # this checkout's Menhir, not whatever is installed
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from scripts.projection_stress import ledger, roles  # noqa: E402


@dataclass(frozen=True)
class Profile:
    namespaces: int
    accounts: int
    writers: int
    hosts_v1: int
    hosts_v2: int
    warmup_s: float
    chaos_s: float
    upgrade_s: float
    writer_upgrade_lag_s: float
    drain_timeout_s: float
    kill_every_s: float
    fail_rate: float
    slow_rate: float
    slow_s: float
    skew: float
    backlog_targets: int


PROFILES = {
    "smoke": Profile(2, 10, 2, 2, 2, 5, 8, 10, 3, 90, 3, 0.05, 0.02, 0.2, 1.1, 300),
    "full": Profile(4, 50, 8, 4, 4, 20, 40, 45, 10, 240, 4, 0.02, 0.01, 0.5, 1.1, 5_000),
    "max": Profile(8, 250, 16, 8, 8, 30, 60, 60, 15, 600, 2, 0.02, 0.01, 0.5, 1.2, 50_000),
}

#: Ports of shared Neo4j instances this harness must never wipe.
_PROTECTED_PORTS = {7687, 7688, 7474}


class Run:
    def __init__(self, args: argparse.Namespace) -> None:
        self.profile = PROFILES[args.profile]
        self.profile_name = args.profile
        self.db = {"uri": args.uri, "user": args.user, "password": args.password, "database": args.database}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = Path(args.run_dir or ROOT / "results" / "projection-stress" / f"{stamp}-{args.profile}").resolve()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.skip_backlog = args.skip_backlog
        self.ctx = mp.get_context("spawn")
        self.control: dict[str, Any] = {"phase": "setup", "fleet_version": 1, "chaos": {}, "stop_hosts": [],
                                        "closed_accounts": [], "lag_ignore_keys": []}
        self.procs: dict[str, Any] = {}
        self.phases: list[dict[str, Any]] = []
        self.notes: dict[str, Any] = {"kills": 0, "restarts": 0, "injected": [], "operator": []}
        self.accounts = [[f"ns-{n}", f"acct-{a:03d}"] for n in range(self.profile.namespaces)
                         for a in range(self.profile.accounts)]
        random.Random(7).shuffle(self.accounts)  # hot accounts spread over namespaces
        self._host_seq = 0
        self._writer_seq = 0

    # -- plumbing --------------------------------------------------------------------------

    def set_control(self, **changes: Any) -> None:
        self.control.update(changes)
        tmp = self.dir / "control.json.tmp"
        tmp.write_text(json.dumps(self.control), encoding="utf-8")
        # On Windows the replace fails while a child has control.json open for reading.
        for attempt in range(200):
            try:
                os.replace(tmp, self.dir / "control.json")
                return
            except PermissionError:
                if attempt == 199:
                    raise
                time.sleep(0.01)

    def phase(self, name: str) -> None:
        now = time.time()
        if self.phases:
            self.phases[-1]["ended"] = now
        self.phases.append({"phase": name, "started": now})
        self.set_control(phase=name)
        print(f"[{time.strftime('%H:%M:%S')}] phase {name}", flush=True)

    def graph(self) -> Any:
        return roles._connect(self.db)

    def start_writer(self) -> None:
        self._writer_seq += 1
        wid = self._writer_seq
        proc = self.ctx.Process(
            target=roles.writer, name=f"writer-{wid}",
            args=(wid, str(self.dir), self.db, self.accounts, self.profile.skew, 1000 + wid),
        )
        proc.start()
        self.procs[f"writer-{wid}"] = proc

    def start_host(self, version: int, *, prepare: bool, policy: str = "none") -> str:
        self._host_seq += 1
        host_id = f"v{version}-{self._host_seq}"
        proc = self.ctx.Process(
            target=roles.host, name=f"host-{host_id}",
            args=(host_id, str(self.dir), self.db, version, prepare, policy),
        )
        proc.start()
        self.procs[f"host-{host_id}"] = proc
        return host_id

    def live_hosts(self, version: int | None = None) -> list[str]:
        return [name for name, proc in self.procs.items()
                if name.startswith("host-") and proc.is_alive()
                and (version is None or name.startswith(f"host-v{version}-"))
                and name.removeprefix("host-") not in self.control["stop_hosts"]]

    # -- phases ----------------------------------------------------------------------------

    def preflight(self) -> None:
        port = urlparse(self.db["uri"]).port
        if port in _PROTECTED_PORTS:
            raise SystemExit(f"refusing to wipe a Neo4j on port {port}: use a disposable instance")
        graph = self.graph()
        try:
            (row,) = graph.execute(
                "OPTIONAL MATCH (m:ProjectionStressMarker) WITH count(m) AS marked "
                "MATCH (n) RETURN marked, count(n) AS nodes"
            ) or [{"marked": 0, "nodes": 0}]
            if row["nodes"] and not row["marked"]:
                raise SystemExit("refusing to wipe: the database is not empty and was not created by this harness")
            while graph.execute("MATCH (n) WITH n LIMIT 5000 DETACH DELETE n RETURN count(*) AS deleted")[0]["deleted"]:
                pass
            graph.execute("CREATE (:ProjectionStressMarker {created_at: datetime()})")
            import menhir
            self.notes["menhir_source"] = str(Path(menhir.__file__).parent)
        finally:
            graph.close()

    def setup(self) -> None:
        from menhir.extensions import RuntimeExtensions
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )
        from menhir.services.projection_upgrade import prepare_projection_definitions

        self.set_control()
        graph = self.graph()
        try:
            queue = ProjectionLifecycleRepository(graph)
            (registration,) = RuntimeExtensions((ledger.extension(1),)).projection_workers()
            prepare_projection_definitions(queue, (registration,))
        finally:
            graph.close()
        self.procs["sampler"] = self.ctx.Process(target=roles.sampler, args=(str(self.dir), self.db), name="sampler")
        self.procs["sampler"].start()

    def warmup(self) -> None:
        self.phase("warmup")
        for _ in range(self.profile.writers):
            self.start_writer()
        for _ in range(self.profile.hosts_v1):
            self.start_host(1, prepare=False)
        time.sleep(self.profile.warmup_s)

    def chaos(self) -> None:
        self.phase("chaos")
        p = self.profile
        self.set_control(chaos={"fail_rate": p.fail_rate, "slow_rate": p.slow_rate, "slow_s": p.slow_s})
        self.inject_poison()
        deadline = time.monotonic() + p.chaos_s
        rng = random.Random(11)
        while time.monotonic() < deadline:
            time.sleep(p.kill_every_s)
            victims = self.live_hosts(1)
            if victims:
                victim = rng.choice(victims)
                self.procs[victim].kill()  # TerminateProcess / SIGKILL: no cleanup, maybe mid-commit
                self.procs[victim].join(5)
                self.notes["kills"] += 1
                self.start_host(1, prepare=False)
                self.notes["restarts"] += 1
        self.set_control(chaos={})

    def inject_poison(self) -> None:
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )

        # An account the v2 policy migrates, so v2 hosts inherit the poison too.
        namespace, account = next(pair for pair in self.accounts[len(self.accounts) // 2:] if pair[1].endswith("1"))
        entry = ledger.Entry("poison-1", time.time_ns(), "poison", 0)
        graph = self.graph()
        try:
            queue = ProjectionLifecycleRepository(graph)
            graph.execute_write(lambda tx: ledger.post_entry(tx, queue, 1, namespace, account, entry))
        finally:
            graph.close()
        key = ProjectionLifecycleRepository.work_key(ledger.DEFINITION_ID, ledger.target(namespace, account))
        self.notes["injected"].append({"id": entry.entry_id, "ns": namespace, "account": account, "work_key": key})
        self.set_control(lag_ignore_keys=[key])

    def upgrade(self) -> None:
        self.phase("upgrade")
        p = self.profile
        # Accounts that close before the deploy: the v2 policy retires their retained work.
        closing = [f"{ns}/{acct}" for ns, acct in self.accounts if acct.endswith("3") and ns.endswith("0")]
        self.set_control(closed_accounts=closing)
        # Rolling deploy: stop every v1 host but one, so pending v1 work piles up for review.
        v1 = self.live_hosts(1)
        straggler = v1[0] if v1 else None
        self.set_control(stop_hosts=[h.removeprefix("host-") for h in v1 if h != straggler])
        time.sleep(3)
        upgrade_started = time.time()
        for _ in range(p.hosts_v2):
            self.start_host(2, prepare=True, policy="ledger")  # all prepare at once
        time.sleep(p.writer_upgrade_lag_s)
        self.set_control(fleet_version=2)
        self.notes["writer_fleet_moved_after_s"] = round(time.time() - upgrade_started, 1)
        time.sleep(max(0.0, p.upgrade_s - p.writer_upgrade_lag_s - 3))
        if straggler:
            self.set_control(stop_hosts=[*self.control["stop_hosts"], straggler.removeprefix("host-")])

    def cli(self, *args: str) -> tuple[int, dict[str, Any], float]:
        env = {**os.environ, "NEO4J_URI": self.db["uri"], "NEO4J_USER": self.db["user"],
               "NEO4J_PASSWORD": self.db["password"], "NEO4J_DATABASE": self.db["database"],
               "ENV_FILE": str(self.dir / "no-such.env"),  # never load the developer's real .env
               "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)])}
        started = time.perf_counter()
        result = subprocess.run(
            [sys.executable, "-c", "from menhir.cli import app; app()", "projections", *args],
            capture_output=True, text=True, env=env, cwd=self.dir, timeout=300,
        )
        seconds = round(time.perf_counter() - started, 2)
        try:
            body = json.loads(result.stdout)
        except ValueError:
            body = {"unparsed_stdout": result.stdout[-500:], "stderr": result.stderr[-1500:]}
        self.notes["operator"].append({"args": list(args), "exit": result.returncode, "seconds": seconds,
                                       "ok": body.get("ok"), "error": body.get("error")})
        return result.returncode, body, seconds

    def operator(self) -> None:
        self.phase("operator")
        code, listed, _ = self.cli("list")
        self.notes["list_attention"] = listed.get("attention", []) if code == 0 else None
        held, after = [], ""
        while True:
            code, page, _ = self.cli("held", "--definition", ledger.DEFINITION_ID, "--limit", "100",
                                     *(["--after", after] if after else []))
            if code != 0:
                break
            held.extend(page["held"])
            if not page.get("next_after"):
                break
            after = page["next_after"]
        current = str(page.get("current_version", 2)) if held else "2"
        self.notes["held_at_operator"] = len(held)
        left = []
        for i, item in enumerate(held):
            base = (item["work_key"], "--generation", str(item["generation"]), "--current-version", current,
                    "--by", "stress-operator")
            if i == 0:
                self.cli("migrate", item["work_key"], "--generation", str(item["generation"]),
                         "--current-version", "1", "--by", "stress-operator")  # must refuse: stale version
                self.cli("migrate", item["work_key"], "--generation", str(item["generation"] + 1),
                         "--current-version", current, "--by", "stress-operator")  # must refuse: generation
            if i % 3 == 0:
                self.cli("migrate", *base)
            elif i % 3 == 1:
                self.cli("retire", *base)
                self.cli("retire", *base, "--apply")
            else:
                left.append(item["work_key"])
        self.notes["left_held_by_operator"] = left
        self.cli("list")

    def drain(self) -> None:
        self.phase("drain")
        self.set_control(stop_writers=True)
        ignore = set(self.control["lag_ignore_keys"])
        deadline = time.monotonic() + self.profile.drain_timeout_s
        graph = self.graph()
        try:
            while time.monotonic() < deadline:
                (row,) = graph.execute(
                    """
                    MATCH (w:ProjectionWorkState {definition_id:$id})
                    WHERE w.generation > coalesce(w.applied_generation,0)
                      AND NOT coalesce(w.review_generation = w.generation AND w.review_definition_version = w.definition_version, false)
                      AND NOT coalesce(w.quarantine_generation = w.generation, false)
                      AND NOT w.work_key IN $ignore
                    RETURN count(w) AS pending
                    """,
                    {"id": ledger.DEFINITION_ID, "ignore": list(ignore)},
                )
                if row["pending"] == 0:
                    break
                time.sleep(1)
            self.notes["drain_seconds"] = round(self.profile.drain_timeout_s - (deadline - time.monotonic()), 1)
            self.notes["drain_timed_out"] = time.monotonic() >= deadline
        finally:
            graph.close()

    def stop_all(self) -> None:
        try:
            self.set_control(stop_all=True)
        finally:
            self._reap()

    def _reap(self) -> None:
        for name, proc in self.procs.items():
            proc.join(30)
            if proc.is_alive():
                proc.kill()
                self.notes.setdefault("force_killed", []).append(name)

    def backlog(self) -> None:
        """Startup preparation over a large retained backlog, then with a malformed row planted."""
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )
        from menhir.services.projection_reconciliation import (
            ProjectionWorkerRegistration,
        )
        from menhir.services.projection_upgrade import prepare_projection_definitions

        self.phase("backlog")
        n = self.profile.backlog_targets
        graph = self.graph()
        result: dict[str, Any] = {"targets": n}
        try:
            queue = ProjectionLifecycleRepository(graph)

            def registration(version: int, policy=None) -> ProjectionWorkerRegistration:
                return ProjectionWorkerRegistration(
                    ledger.backlog_definition(version), lambda _tx, _t: "unused",
                    semantic_hash=f"stress-backlog-v{version}", on_retained_work=policy,
                )

            prepare_projection_definitions(queue, (registration(1),))
            started = time.perf_counter()
            targets = [ledger.target(f"bk-{i % 16}", f"acct-{i:06d}") for i in range(n)]
            for start in range(0, n, 1000):
                queue.dirty_targets(ledger.backlog_definition(1), targets[start:start + 1000], reason="backlog")
            result["seed_seconds"] = round(time.perf_counter() - started, 2)

            started = time.perf_counter()
            (report,) = prepare_projection_definitions(queue, (registration(2),))
            result["prepare_no_policy"] = {"seconds": round(time.perf_counter() - started, 2), **report.__dict__}

            # Plant one malformed retained row in the middle of the work-key order.
            keys = sorted(ProjectionLifecycleRepository.work_key("stress.backlog", t) for t in targets)
            bad = keys[len(keys) // 2]
            graph.execute("MATCH (w:ProjectionWorkState {work_key:$k}) SET w.target_json='{not json'", {"k": bad})
            result["planted_bad_row_position"] = len(keys) // 2

            started = time.perf_counter()
            (report,) = prepare_projection_definitions(queue, (registration(3, lambda _t: "migrate"),))
            result["prepare_migrate_all"] = {"seconds": round(time.perf_counter() - started, 2), **report.__dict__}
            code, body, seconds = self.cli("held", "--definition", "stress.backlog", "--limit", "500",
                                           "--after", keys[len(keys) // 2 - 1])
            result["held_past_bad_row"] = {"exit": code, "ok": body.get("ok"), "error": body.get("error"), "seconds": seconds}
            code, body, _ = self.cli("quarantined", "--definition", "stress.backlog")
            result["quarantined_listed"] = [row.get("work_key") == bad for row in body.get("quarantined", [])]
        finally:
            graph.close()
        self.notes["backlog"] = result

    # -- verification -----------------------------------------------------------------------

    def verify(self) -> dict[str, Any]:
        from menhir.extensions import RuntimeExtensions

        self.phase("verify")
        acked: dict[str, dict[str, Any]] = {}
        for path in (self.dir / "acked").glob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    acked[row["id"]] = row
        graph = self.graph()
        try:
            rows = graph.execute(
                f"MATCH (e:{ledger.ENTRY_LABEL}) RETURN e.entry_id AS id, e.namespace AS ns, e.account AS account, "
                "e.kind AS kind, e.amount AS amount, e.seq AS seq"
            )
            stored = {row["id"]: row for row in rows}
            injected = {item["id"] for item in self.notes["injected"]}
            lost = sorted(set(acked) - set(stored))
            phantom = sorted(set(stored) - set(acked) - injected)
            duplicates = len(rows) - len(stored)

            (cur,) = graph.execute("MATCH (d:ProjectionDefinitionState {definition_id:$id}) RETURN d.current_version AS v",
                                   {"id": ledger.DEFINITION_ID})
            current = int(cur["v"])
            work = {
                (json.loads(r["target_json"])["namespace"], json.loads(r["target_json"])["subject_id"]): r
                for r in graph.execute(
                    """
                    MATCH (w:ProjectionWorkState {definition_id:$id})
                    RETURN w.work_key AS work_key, w.target_json AS target_json, w.generation AS generation,
                           coalesce(w.applied_generation,0) AS applied, w.definition_version AS version,
                           w.applied_definition_version AS applied_version, w.target_present AS present,
                           coalesce(w.review_generation = w.generation
                                    AND w.review_definition_version = w.definition_version, false) AS held,
                           coalesce(w.quarantine_generation = w.generation, false) AS quarantined
                    """,
                    {"id": ledger.DEFINITION_ID},
                )
            }
            views = RuntimeExtensions((ledger.extension(current),)).view_repository(graph)
            by_account: dict[tuple[str, str], list[ledger.Entry]] = {}
            for row in stored.values():
                by_account.setdefault((row["ns"], row["account"]), []).append(
                    ledger.Entry(row["id"], int(row["seq"]), row["kind"], int(row["amount"])))

            poison_keys = {item["work_key"] for item in self.notes["injected"]}
            left = set(self.notes.get("left_held_by_operator", []))
            outcome = {"converged": 0, "converged_at_older_version": 0, "retired": 0, "held_by_operator": 0,
                       "held_other": 0, "quarantined": 0, "poison_stuck": 0}
            mismatches, unconverged, held_other = [], [], []
            for key, w in work.items():
                dirty = w["generation"] > w["applied"]
                if dirty:
                    if w["work_key"] in poison_keys:
                        outcome["poison_stuck"] += 1
                    elif w["held"] and w["work_key"] in left:
                        outcome["held_by_operator"] += 1
                    elif w["held"]:
                        outcome["held_other"] += 1
                        held_other.append(f"{key[0]}/{key[1]}")
                    elif w["quarantined"]:
                        outcome["quarantined"] += 1
                    else:
                        unconverged.append(f"{key[0]}/{key[1]}")
                    continue
                view = views.fetch_current(ledger.VIEW_KIND_NAME, subject=key[1], namespace=key[0])
                if not w["present"]:
                    outcome["retired"] += 1
                    if view is not None:
                        mismatches.append({"account": f"{key[0]}/{key[1]}", "problem": "retired but View present"})
                    continue
                version = int(w["applied_version"] or w["version"])
                expected = ledger.fold_entries(by_account.get(key, []), version)
                actual = view["ledger"] if view else None
                if actual != expected:
                    mismatches.append({"account": f"{key[0]}/{key[1]}", "expected": expected, "actual": actual})
                elif version < current:
                    outcome["converged_at_older_version"] += 1
                else:
                    outcome["converged"] += 1
            receipts = graph.execute(
                "MATCH (r:ProjectionDerivationReceipt {definition_id:$id}) RETURN count(r) AS n, "
                "count(DISTINCT r.work_key + ':' + toString(r.generation)) AS distinct_n",
                {"id": ledger.DEFINITION_ID},
            )[0]
        finally:
            graph.close()
        failures = []
        if lost:
            failures.append(f"{len(lost)} acknowledged writes are missing from the graph")
        if phantom:
            failures.append(f"{len(phantom)} entries exist that no writer acknowledged")
        if duplicates:
            failures.append(f"{duplicates} entry ids are stored more than once")
        if mismatches:
            failures.append(f"{len(mismatches)} converged Views do not equal the fold of their entries")
        if unconverged:
            failures.append(f"{len(unconverged)} targets are still pending with no reason to be")
        if receipts["n"] != receipts["distinct_n"]:
            failures.append("a work generation has more than one derivation receipt")
        return {
            "passed": not failures, "failures": failures, "current_version": current,
            "acked_writes": len(acked), "stored_entries": len(stored), "lost": lost[:20], "phantom": phantom[:20],
            "targets": len(work), "outcome": outcome, "mismatches": mismatches[:10],
            "unconverged": unconverged[:20], "held_other": held_other[:20], "receipts": receipts,
        }

    # -- report -----------------------------------------------------------------------------

    def collect(self) -> dict[str, Any]:
        last: dict[str, dict[str, Any]] = {}
        prepared, prepare_failed, upgrades = [], [], 0
        for path in (self.dir / "events").glob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                event = json.loads(line)
                kind = event.get("event")
                if kind in {"writer_stats", "writer_done", "host_stats", "host_done"}:
                    last[path.name] = event  # the done event if it got that far, else the last stats
                elif kind == "host_prepared":
                    prepared.append(event)
                elif kind == "host_prepare_failed":
                    prepare_failed.append(event)
                elif kind == "writer_upgraded":
                    upgrades += 1
        writers = [e for e in last.values() if e["event"].startswith("writer")]
        hosts = [e for e in last.values() if e["event"].startswith("host")]

        def total(rows: list[dict[str, Any]], field: str) -> int:
            return sum(int(r.get(field, 0)) for r in rows)

        samples = [json.loads(line) for line in (self.dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        samples = [s for s in samples if "error" not in s]
        lag_by_phase: dict[str, dict[str, Any]] = {}
        for s in samples:
            lag_by_phase.setdefault(s["phase"], {"max_ms": 0, "max_pending": 0, "max_held": 0, "values": []})
            bucket = lag_by_phase[s["phase"]]
            bucket["max_ms"] = max(bucket["max_ms"], s["oldest_pending_ms"])
            bucket["max_pending"] = max(bucket["max_pending"], s["pending"])
            bucket["max_held"] = max(bucket["max_held"], s["held"])
            bucket["values"].append(s["oldest_pending_ms"])
        for bucket in lag_by_phase.values():
            bucket["p95_ms"] = roles._percentiles(bucket.pop("values")).get("p95", 0)

        poison_retries: dict[str, int] = {}
        for h in hosts:
            for key, count in (h.get("poison_retries") or {}).items():
                poison_retries[key] = poison_retries.get(key, 0) + count
        writer_p99 = max((w.get("latency_ms", {}).get("p99", 0) for w in writers), default=0)
        writer_p50 = max((w.get("latency_ms", {}).get("p50", 0) for w in writers), default=0)
        commit_p99 = max((h.get("commit_ms", {}).get("p99", 0) for h in hosts), default=0)
        active_s = sum((p.get("ended", time.time()) - p["started"]) for p in self.phases
                       if p["phase"] in {"warmup", "chaos", "upgrade", "operator"})
        applied = total(hosts, "applied")
        superseded = total(hosts, "superseded")
        return {
            "writes": {"acked": total(writers, "acked"), "refused_version": total(writers, "refused_version"),
                       "refused_held": total(writers, "refused_held"), "errors": total(writers, "errors"),
                       "per_second": round(total(writers, "acked") / active_s, 1) if active_s else 0,
                       "latency_p50_ms_worst_writer": writer_p50, "latency_p99_ms_worst_writer": writer_p99,
                       "writers_upgraded": upgrades,
                       "error_samples": [s for w in writers for s in w.get("error_samples", [])][:5]},
            "hosts": {"applied": applied, "superseded": superseded,
                      "superseded_ratio": round(superseded / max(1, applied + superseded), 3),
                      "outdated_refusals": total(hosts, "outdated"), "chaos_failures": total(hosts, "chaos_failed"),
                      "poison_failures": total(hosts, "poison_failed"), "errors": total(hosts, "errors"),
                      "commit_p99_ms_worst_host": commit_p99, "poison_retries": poison_retries,
                      "prepared": [{"host": e["host"], "seconds": e["seconds"], **{k: e["report"][k] for k in (
                          "published", "migrated", "retired", "held", "concurrent", "failed", "note")}}
                          for e in prepared],
                      "prepare_failed": prepare_failed,
                      "error_samples": [s for h in hosts for s in h.get("error_samples", [])][:5]},
            "lag_by_phase": lag_by_phase,
        }

    def gaps(self, metrics: dict[str, Any], verdict: dict[str, Any]) -> list[str]:
        w, h, b = metrics["writes"], metrics["hosts"], self.notes.get("backlog", {})
        out = []
        retries = h["poison_failures"]
        if retries:
            out.append(f"**No retry budget for a failing materializer.** The poison account failed {retries} times "
                       "across hosts and is still pending: nothing counts attempts, backs off or quarantines work "
                       "whose fold keeps raising. Wanted: per-work attempt counts, backoff, and quarantine after N.")
        if h["superseded_ratio"] > 0.05:
            out.append(f"**Hosts duplicate each other's work.** {h['superseded']} of {h['applied'] + h['superseded']} "
                       f"commit attempts ({h['superseded_ratio']:.0%}) lost a race to another host: the fence keeps "
                       "results correct, but every host reads the same pending list. Wanted: claiming or sharding "
                       "of pending work across hosts.")
        if w["refused_version"]:
            out.append(f"**A rolling deploy refuses writes.** {w['refused_version']} writes at v1 were refused after v2 "
                       f"was published; the fleet moved after {self.notes.get('writer_fleet_moved_after_s')}s. Every "
                       "producer must be on the current version. Wanted: accept a write at an older version and "
                       "queue it under the current one.")
        if w["refused_held"]:
            out.append(f"**Held work blocks writes.** {w['refused_held']} writes hit a target with work held for review "
                       "and were refused. Wanted: let new writes queue behind held work, or auto-resolve on write.")
        if h["outdated_refusals"]:
            out.append(f"**An outdated host keeps trying.** The v1 straggler's commits were refused "
                       f"{h['outdated_refusals']} times after the upgrade; it never stops on its own. Wanted: a lane "
                       "that parks itself when its version is no longer current.")
        if verdict["outcome"].get("converged_at_older_version"):
            out.append(f"**Upgrades leave old results in place.** {verdict['outcome']['converged_at_older_version']} "
                       "Views certified at v1 were never recomputed under v2, because nothing re-dirtied them. "
                       "Wanted: a supported re-materialize-all step on upgrade (reconcile_all_targets exists but "
                       "nothing calls it).")
        if w["latency_p99_ms_worst_writer"] > 250:
            out.append(f"**Every write takes the definition lock.** Writer p99 reached {w['latency_p99_ms_worst_writer']} ms "
                       "with every producer and committer serialised on one ProjectionDefinitionState node. "
                       "Wanted: a lock that does not serialise unrelated targets.")
        if b:
            slow = b.get("prepare_no_policy", {}).get("seconds", 0)
            out.append(f"**An upgrade's retained-work pass scales with the backlog.** With {b['targets']} retained "
                       f"items, the pass took {slow}s with no policy (one count) and "
                       f"{b.get('prepare_migrate_all', {}).get('seconds')}s with a migrate-everything policy. Since "
                       "#1145 it runs in each lane's background job, so startup no longer waits for it, but the "
                       "upgrade takes this long to settle. Wanted: faster migration writes (see the lock gap).")
            mig = b.get("prepare_migrate_all", {})
            if mig.get("note") == "retained_read_failed":
                out.append(f"**One bad row hides the rest** (#1146). After a malformed row planted at position "
                           f"{b['planted_bad_row_position']}, preparation migrated {mig.get('migrated')} of "
                           f"{b['targets']} and stopped; `held` past it answered: {b.get('held_past_bad_row', {}).get('error')}")
        failed = [p for p in h["prepared"] if p.get("failed")]
        if failed and not self.notes.get("list_attention"):
            # Every preparing host asks the policy about the same retained items, so hosts overlap.
            out.append(f"**Policy errors are silent at runtime.** Up to {max(p['failed'] for p in failed)} retained "
                       f"items got an invalid policy answer on each of {len(failed)} hosts "
                       f"({sum(p['failed'] for p in failed)} answers in all) and stayed held; only a log line says "
                       "so. Wanted: surface the "
                       "preparation report (counts, failures) in status and `menhir projections list`.")
        if b and b.get("held_past_bad_row", {}).get("ok") is False:
            out.append("**`held` cannot page past a bad row.** It answered: "
                       f"{b['held_past_bad_row'].get('error')}")
        if verdict["outcome"].get("held_other"):
            out.append(f"**Held work has no owner.** {verdict['outcome']['held_other']} targets are still held that the "
                       "operator never saw in this run (held after the operator pass). Wanted: alerts or a status "
                       "signal when held work ages.")
        return out

    def report(self, verdict: dict[str, Any]) -> None:
        metrics = self.collect()
        gaps = self.gaps(metrics, verdict)
        data = {"profile": self.profile_name, "settings": asdict(self.profile), "phases": self.phases,
                "notes": self.notes, "metrics": metrics, "verification": verdict, "gaps": gaps}
        (self.dir / "report.json").write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        w, h = metrics["writes"], metrics["hosts"]
        ops = self.notes["operator"]
        lines = [
            f"# Projection stress run: {self.profile_name}",
            "",
            f"**Verification: {'PASSED' if verdict['passed'] else 'FAILED'}**"
            + ("" if verdict["passed"] else " - " + "; ".join(verdict["failures"])),
            "",
            "## Load",
            "",
            "| | |",
            "| --- | --- |",
            f"| Accounts (targets) | {len(self.accounts)} in {self.profile.namespaces} namespaces |",
            f"| Writers / v1 hosts / v2 hosts | {self.profile.writers} / {self.profile.hosts_v1} / {self.profile.hosts_v2} |",
            f"| Writes acknowledged | {w['acked']} ({w['per_second']}/s) |",
            f"| Writer latency, worst writer p50 / p99 | {w['latency_p50_ms_worst_writer']} / {w['latency_p99_ms_worst_writer']} ms |",
            f"| Writes refused: old version / held target / error | {w['refused_version']} / {w['refused_held']} / {w['errors']} |",
            f"| Commits applied / lost a race | {h['applied']} / {h['superseded']} ({h['superseded_ratio']:.0%}) |",
            f"| Commit p99, worst host | {h['commit_p99_ms_worst_host']} ms |",
            f"| Injected failures / poison failures / other errors | {h['chaos_failures']} / {h['poison_failures']} / {h['errors']} |",
            f"| Hosts killed and restarted | {self.notes['kills']} |",
            f"| Outdated-host refusals | {h['outdated_refusals']} |",
            f"| Drain | {self.notes.get('drain_seconds')}s{' (timed out)' if self.notes.get('drain_timed_out') else ''} |",
            "",
            "## Lag (age of the oldest pending work, poison excluded)",
            "",
            "| Phase | max | p95 | max pending | max held |",
            "| --- | --- | --- | --- | --- |",
            *[f"| {phase} | {v['max_ms']} ms | {v['p95_ms']} ms | {v['max_pending']} | {v['max_held']} |"
              for phase, v in metrics["lag_by_phase"].items()],
            "",
            "## Upgrade",
            "",
            "| Host | seconds | migrated | retired | held | concurrent | failed | note |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
            *[f"| {p['host']} | {p['seconds']} | {p['migrated']} | {p['retired']} | {p['held']} | {p['concurrent']} "
              f"| {p['failed']} | {p['note']} |" for p in h["prepared"]],
            "",
            f"Operator: {len(ops)} CLI calls, {sum(1 for o in ops if o['exit'] == 0)} succeeded, "
            f"{sum(1 for o in ops if o['exit'] == 1)} refused, {sum(1 for o in ops if o['exit'] not in (0, 1))} failed; "
            f"slowest {max((o['seconds'] for o in ops), default=0)}s. Held when the operator arrived: "
            f"{self.notes.get('held_at_operator')}; left held on purpose: {len(self.notes.get('left_held_by_operator', []))}. "
            f"`menhir projections list` flagged {len(self.notes.get('list_attention') or [])} host passes for attention.",
            "",
            "## Final state",
            "",
            "| | |",
            "| --- | --- |",
            *[f"| {k.replace('_', ' ')} | {v} |" for k, v in verdict["outcome"].items()],
            f"| entries stored / acknowledged | {verdict['stored_entries']} / {verdict['acked_writes']} |",
            "",
        ]
        if self.notes.get("backlog"):
            b = self.notes["backlog"]
            lines += ["## Backlog probe", "", "```json", json.dumps(b, indent=2, default=str), "```", ""]
        lines += ["## Gaps this run hit", "", *[f"{i}. {g}" for i, g in enumerate(gaps, 1)], ""]
        if not verdict["passed"]:
            lines += ["## Verification detail", "", "```json",
                      json.dumps({k: verdict[k] for k in ("lost", "phantom", "mismatches", "unconverged")}, indent=2, default=str),
                      "```", ""]
        (self.dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
        print("\n".join(lines[:4]), flush=True)
        print(f"report: {self.dir / 'report.md'}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--uri", required=True, help="bolt URI of a DISPOSABLE Neo4j; it is wiped")
    parser.add_argument("--user", default="neo4j")
    parser.add_argument("--password", required=True)
    parser.add_argument("--database", default="neo4j")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="smoke")
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--skip-backlog", action="store_true")
    args = parser.parse_args()
    run = Run(args)
    verdict: dict[str, Any] = {"passed": False, "failures": ["the run did not reach verification"], "outcome": {}}
    try:
        run.preflight()
        run.setup()
        run.warmup()
        run.chaos()
        run.upgrade()
        run.operator()
        run.drain()
    finally:
        run.stop_all()
    if not run.skip_backlog and run.profile.backlog_targets:
        run.backlog()
    verdict = run.verify()
    run.phase("done")
    run.report(verdict)
    return 0 if verdict["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
