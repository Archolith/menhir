# Projection extension stress harness (#725)

This harness pushes Menhir's projection extension runtime as hard as one machine can. It then reports what broke, what slowed down, and which missing features the run ran into.

**It wipes the Neo4j it is given.** Point it only at a disposable instance:
- It refuses ports 7687, 7688 and 7474.
- It refuses any database that is not empty unless that database was created by an earlier run of the harness (it checks for a marker node).

```bash
# A disposable Neo4j, for example on a test box (bind it to localhost only):
docker run -d --name menhir-projection-stress -p 127.0.0.1:17727:7687 \
  -e NEO4J_AUTH=neo4j/testpassword neo4j:2026.11.0-community

python scripts/projection_stress/run.py --uri bolt://127.0.0.1:17727 --password testpassword --profile smoke
python scripts/projection_stress/run.py --uri bolt://127.0.0.1:17727 --password testpassword --profile full
```

The harness imports Menhir from this checkout's `src/`, not from the installed package. The report records which source tree it used.

## What it does

The workload is a deliberately strict extension, `ledger.py`, with one target per account. Each account's View holds:
- the balance;
- the entry count;
- a checksum of every entry id that was folded in.

A lost, duplicated or stale materialization therefore shows up as an exact mismatch, not as a plausible-looking number.

The three versions really do change results:
- v1 ignores fees;
- v2 subtracts them;
- v3 adds a running high-water mark.

### Process roles (`roles.py`)

Each role runs in its own process, with its own Neo4j driver.

- **Writers** post entries as fast as Neo4j accepts them.
  - Hot accounts follow a Zipf distribution.
  - Each write queues the target in the same transaction as the record, as a real producer must.
  - Writers stay on their version until a write is refused and the fleet has moved on.
- **Hosts** drain pending work the way a scheduler lane does.
  - They share no lease: every host reads the same pending list and commits through the repository's fence, as separate Menhir processes on separate machines would.
  - v2 hosts publish v2 and then, as Menhir's lanes do, run the retained-work pass in short slices between drain polls, recording each report for `menhir projections list`. The policy:
    - holds accounts ending in 7;
    - retires closed accounts;
    - returns a wrong-typed answer for accounts ending in 9;
    - migrates everything else.
- **The sampler** records once a second:
  - queue depth;
  - held and quarantined counts;
  - the age of the oldest pending work.

### Phases (`run.py`)

| Phase | What happens |
| --- | --- |
| warmup | Writers and v1 hosts run. |
| chaos | Every few seconds a host is killed with no cleanup, possibly mid-commit, and then restarted. Materializers fail and stall at random. One account gets a poison entry that its fold can never accept. |
| upgrade | A rolling deploy under traffic. Some accounts close. All v1 hosts but one stop. Every v2 host publishes and starts its retained-work pass at once. Writers keep posting at v1 until the fleet moves on. The straggler is stopped last. |
| operator | The real `menhir projections` CLI pages through held work. It migrates a third, retires a third (dry run, then `--apply`) and leaves a third, and it checks that a stale version and a stale generation are refused. |
| drain | Writers stop and hosts drain until only intentionally stuck work is left. |
| backlog | A separate definition gets a large retained backlog. Startup preparation is timed with no policy and with a migrate-everything policy, after a malformed row has been planted in the middle of it. |
| verify | Every acknowledged write must exist, and nothing else may. Every converged View must equal the fold of its entries at its version. Every retired target must have no View. No generation may have two receipts. |

## Output

Each run writes a directory under `results/projection-stress/`, which is git-ignored, or wherever `--run-dir` points:

- `report.md` and `report.json`. The report covers:
  - load and latency;
  - lag by phase;
  - what each v2 host's preparation did;
  - the operator's CLI results;
  - the final state of every target;
  - the backlog probe;
  - **the gaps this run hit**: each one is a concrete number, plus the feature that would remove it.
- `samples.jsonl`, `events/*.jsonl` and `acked/*.jsonl`: the raw time series, per-process events, and every acknowledged write.

The run exits with status 0 only if verification passes.

## Profiles

| Profile | Targets | Writers | Hosts v1 / v2 | Active phases | Backlog |
| --- | --- | --- | --- | --- | --- |
| smoke | 20 | 2 | 2 / 2 | about 25 s | 300 |
| full | 200 | 8 | 4 / 4 | about 2 min | 5,000 |
| max | 2,000 | 16 | 8 / 8 | about 3 min | 50,000 |

`--skip-backlog` skips the backlog probe.
