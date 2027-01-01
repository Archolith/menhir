from pathlib import Path
import sys, subprocess, secrets, uuid, time, json, os, hashlib
import shutil


def guard():
    if shutil.disk_usage(".").free < 5 * 2**30:
        raise RuntimeError("disk reserve")


from menhir.infrastructure.structure_proofs import ProofResult, read_compiled_proof


def answer(claim, artifact=None):
    return read_compiled_proof(r, claim, "Target.lean::Probe.target", artifact=artifact)


from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.neo4j_backend import Neo4jBackend
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_identity_binding import (
    bind_project_identity,
    binding_host,
    root_key_for,
)
from menhir.infrastructure.structure_write_fence import IdentityClaim
from menhir.infrastructure.structure_publication import _scan_cost, STEP_COST_KB

folder = Path("live-db-" + secrets.token_hex(5)).resolve()
guard()


def start():
    global p, r, backend
    pw = secrets.token_hex(24)
    p = subprocess.Popen(
        [
            "java",
            "-Xmx1500m",
            "-XX:ActiveProcessorCount=2",
            "-cp",
            ".;neo1880/neo4j-community-2026.11.0/lib/*",
            "ColdIndexedGraph",
            str(folder),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    r = Neo4jRepository("bolt://127.0.0.1:27683", "neo4j", "neo4j", pw)
    backend = Neo4jBackend(r)
    p.stdin.write(pw + "\n")
    p.stdin.flush()
    for raw in p.stdout:
        if raw.strip() == "READY":
            break
    else:
        raise RuntimeError("startup")


def stop():
    r.close()
    p.stdin.close()
    print("shutdown", p.wait(timeout=300))


def q(s, **args):
    return r.execute(s, args, timeout_s=120)


def report(**kw):
    print(json.dumps(kw, sort_keys=True), flush=True)


def mark(file, content):
    old = file.stat().st_mtime if file.exists() else 0
    file.write_text(content, encoding="utf8")
    stamp = max(time.time(), old + 2)
    os.utime(file, (stamp, stamp))


def scan(root, claim, stage):
    guard()
    g = backend.begin_structure_scan(claim)
    t = time.perf_counter()
    s = ProjectScanner().scan(root, function_folders=["."])
    s.project_id = claim.project_id
    s.identity_generation = claim.generation
    s.scan_generation = g
    assert (
        not s.truncated_symbol_files
        and not s.partial_index
        and not s.import_sources_unread
    )
    publish(root, claim, stage, s, t)
    return s


def publish(root, claim, stage, s, t):
    calls = []

    def observer(frame, event, arg):
        if event != "call":
            return
        c = frame.f_code
        if (
            c.co_name
            in (
                "write_project",
                "_save_files",
                "apply",
                "delete_symbols_not_in",
                "write_symbols",
                "merge_symbols",
            )
            and "structure_" in c.co_filename
        ):
            calls.append(c.co_name)

    sys.setprofile(observer)
    try:
        result = backend.write_project_structure(
            s, "rescan-research", "rescan-research", host=claim.host
        )
    finally:
        sys.setprofile(None)
    mode = "single" if "write_project" in calls else "folder"
    counts = {n: calls.count(n) for n in set(calls)}
    report(
        project=root.name,
        stage=stage,
        gen=s.scan_generation,
        cost=_scan_cost(s),
        limit=STEP_COST_KB,
        files=len(s.files),
        symbols=len(s.symbols),
        mode=mode,
        calls=counts,
        result=result,
        seconds=round(time.perf_counter() - t, 3),
    )
    assert mode == ("folder" if root.name.startswith("Big") else "single") and counts


def bind(root, uid):
    host = binding_host()
    b = bind_project_identity(
        r, project_id=uid, root_path=str(root), host=host, repository=""
    )
    return IdentityClaim(
        project_id=uid,
        root_key=root_key_for(str(root)),
        generation=b.claim_generation,
        host=host,
    )


def snapshot(uid):
    rows = q(
        """MATCH (s:Entity {structure_project_id:$uid, structure_role:'symbol'})
 WHERE s.structure_path IN $paths OPTIONAL MATCH (s)-[e:PROOF_USES]->(d)
 RETURN s.name AS name,elementId(s) AS id,s.symbol_line AS line,s.proof_state AS status,s.proof_hash AS digest,keys(s) AS keys,
 collect([d.name,elementId(e),properties(e)]) AS edges""",
        uid=uid,
        paths=[
            "Base.lean::Probe.left",
            "Base.lean::Probe.right",
            "Target.lean::Probe.target",
            "Target.lean::Probe.sibling",
            "Target.lean::Probe.renamed",
            "Caller.lean::Probe.caller",
            "Caller.lean::Probe.control",
        ],
    )
    return {x["name"]: x for x in rows}


from menhir.infrastructure.structure_proofs import (
    CompiledProof,
    publish_compiled_proofs,
    StaleStructureScan,
)
import re

before, after = Path("compiler-fixed.log").read_text().split("after ")


def pairs(compiler):
    return sorted(
        x + "->" + y for x, y in re.findall(r"Probe\.(\w+) #\[Probe\.(\w+)\]", compiler)
    )


def refresh(claim, scan, compiler, invalid=False, artifact=None):
    paths = {
        x.name: (x.file_path + "::Probe." + x.name, x.proof_hash)
        for x in scan.symbols
        if x.parent == "Probe"
    }
    proofs = []
    for pair in pairs(compiler):
        x, y = pair.split("->")
        proofs.append(
            CompiledProof(*paths[x], (paths[y][0] if not invalid else "missing",))
        )
    publish_compiled_proofs(
        r,
        claim,
        project=scan.name,
        generation=scan.scan_generation,
        artifact=hashlib.sha256((artifact or compiler).encode()).hexdigest(),
        proofs=proofs,
    )


def reject(fn):
    try:
        fn()
    except StaleStructureScan:
        return
    raise AssertionError("invalid refresh accepted")


def evidence(root, uid, stage):
    state = snapshot(uid)
    pairs = sorted(
        a + "->" + b[0] for a, v in state.items() for b in v["edges"] if b[0]
    )
    report(
        project=root.name,
        check=stage,
        pairs=pairs,
        identity={k: v["id"] for k, v in state.items()},
        lines={k: v["line"] for k, v in state.items()},
        edgeProps=[b[2] for v in state.values() for b in v["edges"] if b[0]],
        status={k: v["status"] for k, v in state.items()},
    )
    return pairs


def exercise(root, large):
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    uid = str(uuid.uuid4())
    claim = bind(root, uid)
    mark(
        root / "Base.lean",
        "namespace Probe\ntheorem left : True := True.intro\ntheorem right : True := True.intro\nend Probe\n",
    )
    old = "import Base\nnamespace Probe\ntheorem target : True := left\ntheorem sibling : True := right\nend Probe\n"
    mark(root / "Target.lean", old)
    caller = "import Target\nnamespace Probe\ntheorem caller : True := target\ntheorem control : True := left\nend Probe\n"
    mark(root / "Caller.lean", caller)
    if large:
        (root / "Pad").mkdir()
        for i in range(30):
            mark(
                root / "Pad" / ("Part%d.lean" % i),
                "".join(
                    "theorem pad%d_%d : True := True.intro\n" % (i, j)
                    for j in range(90)
                ),
            )
    first = scan(root, claim, "initial")
    q(
        "MATCH (n:Entity {structure_project_id:$uid,structure_path:'Target.lean::Probe.target'}) CREATE (:ProbeNote {uid:$uid})-[:ANCHORED_TO]->(n)",
        uid=uid,
    )
    refresh(claim, first, before)
    assert answer(claim) == ProofResult("current", ("Base.lean::Probe.left",))
    assert answer(claim, "0" * 64) == ProofResult("stale")
    target_id = snapshot(uid)["target"]["id"]
    base = evidence(root, uid, "seed")
    assert base == pairs(before)
    scan(root, claim, "noop")
    assert evidence(root, uid, "noop") == base
    mark(root / "Target.lean", old)
    scan(root, claim, "touch")
    assert evidence(root, uid, "touch") == base
    stamp = (root / "Target.lean").stat().st_mtime_ns
    mark(root / "Target.lean", old.replace(":= left", ":= right"))
    os.utime(root / "Target.lean", ns=(stamp, stamp))
    from unittest.mock import patch
    from menhir.infrastructure import structure_proofs

    def interrupted(*args):
        reconcile(*args)
        raise InterruptedError("induced interruption")

    reconcile = structure_proofs.reconcile_sources
    with patch.object(structure_proofs, "reconcile_sources", interrupted):
        try:
            scan(root, claim, "interrupt")
        except InterruptedError:
            pass
        else:
            raise AssertionError("failed to interrupt")
    assert evidence(root, uid, "interrupted") == base
    assert answer(claim) == ProofResult("stale")
    expected = [k for k in base if not k.startswith("target->")]
    for stage in ["body", "repeat", "line"]:
        if stage == "line":
            mark(
                root / "Target.lean",
                old.replace(":= left", ":= right").replace(
                    "theorem target", chr(10) + "theorem target"
                ),
            )
        current = scan(root, claim, stage)
        assert evidence(root, uid, stage) == expected
        assert snapshot(uid)["target"]["status"] == "pending"
        assert answer(claim) == ProofResult("pending")
    reject(lambda: refresh(claim, first, before))
    reject(lambda: refresh(claim, current, before))
    reject(lambda: refresh(claim, current, after, True))
    assert evidence(root, uid, "rollback") == expected
    refresh(claim, current, after)
    refresh(claim, current, after)
    reject(lambda: refresh(claim, current, before))
    assert evidence(root, uid, "verified") == pairs(after)
    assert snapshot(uid)["target"]["status"] == "current"
    assert snapshot(uid)["target"]["id"] == target_id
    assert q(
        "MATCH (:ProbeNote {uid:$uid})-[:ANCHORED_TO]->(n) RETURN count(n) AS c",
        uid=uid,
    ) == [{"c": 1}]
    current = scan(root, claim, "artifact-only")
    refresh(claim, current, after, artifact=after + "new build")
    assert evidence(root, uid, "artifact-only") == pairs(after)

    from menhir.infrastructure.structure_proof_bulk import (
        ProofRow,
        inspect_manifest,
        refresh_bulk,
        repair_sources,
    )

    def records():
        path = {x.name: x for x in current.symbols if x.parent == "Probe"}
        for name, x in sorted(
            path.items(), key=lambda item: item[1].file_path + "::Probe." + item[0]
        ):
            targets = tuple(
                (path[t].file_path + "::Probe." + t, t == "right")
                for a, t in (p.split("->") for p in pairs(after))
                if a == name
            )
            yield ProofRow(x.file_path + "::Probe." + name, x.proof_hash, targets)

    current = scan(root, claim, "bulk")
    kw = dict(
        project=current.name,
        generation=current.scan_generation,
        artifact="b" * 64,
        revision="v1",
        export_revision="v1",
        rows=records,
        expected=inspect_manifest(records),
        budget=3,
    )

    def interrupt(n, l):
        raise InterruptedError

    try:
        refresh_bulk(r, claim, **kw, progress=interrupt)
    except InterruptedError:
        pass
    else:
        raise AssertionError("no interrupt")
    assert answer(claim) == ProofResult("stale")
    requested = frozenset({"Target.lean::Probe.target"})
    reject(lambda: repair_sources(r, claim, paths=requested, **kw))
    # A surplus edge and a wrong statement flag must be repaired by replacement.
    q(
        "MATCH (s:Entity {structure_project_id:$id,structure_path:'Target.lean::Probe.target'})-[e:PROOF_USES]->(t), (u:Entity {structure_project_id:$id,structure_path:'Base.lean::Probe.left'}) SET e.in_statement=false CREATE (s)-[:PROOF_USES]->(u)",
        id=uid,
    )
    for _ in range(2):
        refresh_bulk(r, claim, **kw)
        assert answer(claim) == ProofResult("current", ("Base.lean::Probe.right",))
        assert evidence(root, uid, "bulk") == pairs(after)
        assert snapshot(uid)["target"]["edges"][0][2] == {"in_statement": True}
    reject(lambda: refresh_bulk(r, claim, **{**kw, "artifact": "f" * 64}))
    # A selected replay must be atomic, preserve other sources and handle zero targets.
    original_control = snapshot(uid)["control"]["edges"]
    q(
        """
        MATCH (n:Entity {structure_project_id:$id,structure_path:'Target.lean::Probe.target'})
              -[e:PROOF_USES]->(t)
        MATCH (z:Entity {structure_project_id:$id,structure_path:'Base.lean::Probe.left'})
        SET e.in_statement=false
        CREATE (n)-[:PROOF_USES]->(z), (z)-[:PROOF_USES]->(t)
        """,
        id=uid,
    )
    reject(
        lambda: repair_sources(
            r, claim, paths=requested, **{**kw, "artifact": "f" * 64}
        )
    )
    assert len(snapshot(uid)["target"]["edges"]) == 2
    assert repair_sources(r, claim, paths=requested, **kw) == (1, 1)
    assert snapshot(uid)["target"]["edges"][0][2] == {"in_statement": True}
    assert repair_sources(
        r, claim, paths=frozenset({"Base.lean::Probe.left"}), **kw
    ) == (1, 0)
    assert snapshot(uid)["control"]["edges"] == original_control
    assert evidence(root, uid, "selective") == pairs(after)
    assert answer(claim) == ProofResult("current", ("Base.lean::Probe.right",))
    return uid, root, claim


try:
    start()
    q(
        "CREATE CONSTRAINT project_identity_path IF NOT EXISTS FOR (n:Entity) REQUIRE (n.structure_project_id,n.structure_path) IS UNIQUE"
    )
    q(
        "CREATE INDEX project_path IF NOT EXISTS FOR (e:Entity) ON (e.structure_project,e.structure_path)"
    )
    q("CALL db.awaitIndexes(60)")
    uids = []
    report(
        baseline=q("MATCH (n) RETURN count(n) AS n"),
        proof=q("MATCH ()-[e:PROOF_USES]->() RETURN count(e) AS n"),
    )
    run = Path("trials-" + secrets.token_hex(4)).resolve()
    run.mkdir()
    report(run=run.name)
    for large in (False, True):
        root = run / ("Big" + run.name[-6:] if large else "Small" + run.name[-6:])
        uid, root, claim = exercise(root, large)
        report(project=root.name, uid=uid)
        uids.append((uid, root, claim))
    clean = run / ("Clean" + run.name[-6:])
    clean.mkdir()
    subprocess.run(["git", "init", "-q", str(clean)], check=True)
    for f in uids[0][1].glob("*.lean"):
        shutil.copyfile(f, clean / f.name)
    clean_uid = str(uuid.uuid4())
    clean_claim = bind(clean, clean_uid)
    rebuild = scan(clean, clean_claim, "clean")
    refresh(clean_claim, rebuild, after)
    canonical = evidence(clean, clean_uid, "clean")
    assert canonical == pairs(after)
    stop()
    start()
    assert evidence(clean, clean_uid, "restart-clean") == canonical
    for uid, root, claim in uids:
        assert evidence(run, uid, "restart") == canonical
        assert answer(claim) == ProofResult("current", ("Base.lean::Probe.right",))
        assert snapshot(uid)["target"]["status"] == "current"
    for uid, root, claim in uids:
        if (root / "Pad").exists():
            (root / "Pad").rename(run / "oldPad")
            scan(root, claim, "shrink")
            assert evidence(root, uid, "shrink") == pairs(after)
        f = root / "Target.lean"
        mark(f, f.read_text().replace("theorem target", "theorem renamed"))
        scan(root, claim, "rename")
        assert evidence(root, uid, "rename") == ["control->left", "sibling->right"]
        assert answer(claim) == ProofResult("absent")
        state = snapshot(uid)
        assert (
            "target" not in state
            and state["caller"]["status"] == "pending"
            and state["renamed"]["status"] == "pending"
        )
        f.rename(run / (root.name + ".bak"))
        scan(root, claim, "delete")
        assert evidence(root, uid, "delete") == ["control->left"]
        assert not {"target", "renamed", "sibling"} & snapshot(uid).keys()
        if uid == uids[0][0]:
            assert evidence(root, uids[1][0], "isolation") == pairs(after)
    print("PASS")
finally:
    if p.poll() is None:
        stop()
