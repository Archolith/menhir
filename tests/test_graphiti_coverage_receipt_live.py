"""Live counterexamples for the Graphiti coverage receipt binding (#469).

SAFETY PROPERTY. A receipt counts only while ``bound_state = processing_state`` and ``bound_at``
equals ``processing_completed_at``. Any later transition, or a writer that does not carry a
receipt, must make an old receipt read ``unknown`` (``stale`` for PENDING/ENRICHING), never its
old outcome.

WHY ONLINE. The binding is Neo4j's own statement clock (``datetime()``) compared as epochSeconds
plus nanosecond across two properties; no offline fake can show the clocks agree or diverge.

Run with:  pytest --run-online -m online tests/test_graphiti_coverage_receipt_live.py
"""

from __future__ import annotations

import time
import uuid as uuidlib

import pytest

from menhir.domain.graphiti_coverage_receipt import GraphitiCoverageReceipt, coverage_outcome_cypher
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.episode_maintenance import EpisodeMaintenanceRepository
from menhir.infrastructure.ingest_receipt_inventory import read_graphiti_coverage

pytestmark = [pytest.mark.online]

VERSION = "1"
WORKER = "worker-a"
TEXT = "I keep 25 postcards in the blue album"


def _receipt(outcome: str, reason: str | None = None, version: str = VERSION):
    return GraphitiCoverageReceipt(
        stage_version=version, outcome=outcome, reason=reason, menhir_build="t", graphiti_build="t"
    )


@pytest.fixture
def tag(test_neo4j_repo):
    t = f"gcov-{uuidlib.uuid4().hex[:10]}"
    try:
        yield t
    finally:
        test_neo4j_repo.execute("MATCH (n {test_tag: $t}) DETACH DELETE n", params={"t": t})


@pytest.fixture
def repo(test_neo4j_repo):
    r = EpisodeLifecycleRepository()
    r.neo4j = test_neo4j_repo
    return r


def _uid(prefix):
    return f"{prefix}-{uuidlib.uuid4().hex[:10]}"


def _episode(raw, tag, ns, extra=""):
    uid = _uid("ep")
    raw.execute(
        "CREATE (n:Episodic {uuid: $u, name: $u, content: $text, namespace: $ns, "
        "processing_state: 'PENDING', processing_attempts: 0, "
        "queued_at: datetime('2000-01-01T00:00:00Z'), test_tag: $tag}) " + extra,
        params={"u": uid, "text": TEXT, "ns": ns, "tag": tag, "store_only": EXTRACTION_MODE_STORE_ONLY},
    )
    return uid


def _claim(repo, uid, worker=WORKER):
    claimed = repo.claim_pending_episode(uid, max_attempts=3, worker_id=worker, lease_seconds=60)
    assert claimed is not None, "claim_pending_episode must succeed for a PENDING episode"
    return claimed["processing_started_at"]


def _node(raw, uid):
    rows = raw.execute("MATCH (n:Episodic {uuid: $u}) RETURN properties(n) AS p", params={"u": uid})
    return rows[0]["p"]


def _outcome(raw, uid, declared=VERSION):
    """The census expression evaluated on this one node."""
    rows = raw.execute(
        f"MATCH (n:Episodic {{uuid: $u}}) RETURN {coverage_outcome_cypher('n')} AS outcome",
        params={"u": uid, "graphiti_declared_version": declared},
    )
    return rows[0]["outcome"]


def _census(raw, ns, declared=VERSION):
    cov = read_graphiti_coverage(raw, [ns], declared_version=declared)
    assert cov is not None
    return dict(cov.outcomes)


def _ready_with_receipt(repo, raw, tag, ns, receipt):
    uid = _episode(raw, tag, ns)
    started = _claim(repo, uid)
    assert repo.mark_episode_ready(
        uid, worker_id=WORKER, claim_started_at=started, resolved_episode_uuid=_uid("res"),
        nodes_touched=0, edges_touched=0, coverage=receipt,
    )
    return uid


def test_ready_receipt_is_complete_then_requeue_is_stale(test_neo4j_repo, repo, tag):
    """Fails if a READY->PENDING requeue leaves the old receipt readable as complete."""
    ns = _uid("ns")
    uid = _ready_with_receipt(repo, test_neo4j_repo, tag, ns, _receipt("complete"))
    assert _outcome(test_neo4j_repo, uid) == "complete"
    assert _census(test_neo4j_repo, ns) == {"complete": 1}

    maint = EpisodeMaintenanceRepository()
    maint.neo4j = test_neo4j_repo
    assert maint.reset_zero_extraction_episodes() >= 1
    assert _node(test_neo4j_repo, uid)["processing_state"] == "PENDING"

    assert _outcome(test_neo4j_repo, uid) == "stale"
    assert _census(test_neo4j_repo, ns) == {"stale": 1}


def test_receiptless_failed_writer_clears_receipt(test_neo4j_repo, repo, tag):
    """Fails if mark_episode_failed without coverage leaves the READY receipt or its outcome."""
    ns = _uid("ns")
    uid = _ready_with_receipt(repo, test_neo4j_repo, tag, ns, _receipt("complete"))
    assert _outcome(test_neo4j_repo, uid) == "complete"

    assert repo.mark_episode_failed(uid, "boom", worker_id=None) is True

    assert _node(test_neo4j_repo, uid)["processing_state"] == "FAILED"
    assert _outcome(test_neo4j_repo, uid) == "unknown"
    assert _census(test_neo4j_repo, ns) == {"unknown": 1}


def test_raw_ready_rewrite_without_receipt_fields_reads_unknown(test_neo4j_repo, repo, tag):
    """Fails if the binding stops comparing bound_at with processing_completed_at: a writer
    that moves only the completion clock (state stays READY) would keep reading complete."""
    ns = _uid("ns")
    uid = _ready_with_receipt(repo, test_neo4j_repo, tag, ns, _receipt("complete"))
    assert _outcome(test_neo4j_repo, uid) == "complete"

    time.sleep(0.05)
    test_neo4j_repo.execute(
        "MATCH (n:Episodic {uuid: $u}) "
        "SET n.processing_state = 'READY', n.processing_completed_at = datetime()",
        params={"u": uid},
    )

    assert _outcome(test_neo4j_repo, uid) == "unknown"
    assert _census(test_neo4j_repo, ns) == {"unknown": 1}


def test_stale_attempt_cannot_write_receipt(test_neo4j_repo, repo, tag):
    """Fails if the claim-instant fence is dropped when a receipt is passed."""
    ns = _uid("ns")
    uid = _episode(raw := test_neo4j_repo, tag, ns)
    old = _claim(repo, uid)
    raw.execute(
        "MATCH (n:Episodic {uuid: $u}) SET n.processing_state = 'PENDING', "
        "n.processing_owner = null, n.processing_lease_expires_at = null",
        params={"u": uid},
    )
    _claim(repo, uid)

    wrote = repo.mark_episode_ready(
        uid, worker_id=WORKER, claim_started_at=old, resolved_episode_uuid="r",
        nodes_touched=1, edges_touched=1, coverage=_receipt("complete"),
    )

    assert wrote is False
    node = _node(raw, uid)
    assert node["processing_state"] == "ENRICHING"
    assert [k for k in node if k.startswith("ingest_graphiti_cov_") and node[k] is not None] == []
    assert _outcome(raw, uid) == "stale"


def test_failed_receipt_reads_failed(test_neo4j_repo, repo, tag):
    """Fails if FAILED+failed receipts stop mapping to the failed outcome."""
    ns = _uid("ns")
    uid = _episode(test_neo4j_repo, tag, ns)
    started = _claim(repo, uid)

    assert repo.mark_episode_failed(
        uid, "boom", worker_id=WORKER, claim_started_at=started,
        coverage=_receipt("failed", "RuntimeError"),
    )

    assert _outcome(test_neo4j_repo, uid) == "failed"
    assert _census(test_neo4j_repo, ns) == {"failed": 1}


def _verbatim_world(raw, repo, tag):
    ns = _uid("ns")
    tid = _uid("turn")
    raw.execute(
        "CREATE (:TurnEvidence {turn_id: $tid, role: 'user', declarant: 'user', text: $text, "
        "namespace: $ns, recorded_at: datetime(), test_tag: $tag})",
        params={"tid": tid, "text": TEXT, "ns": ns, "tag": tag},
    )
    client = _episode(raw, tag, ns)
    assert repo.link_episode_admission(episode_uuid=client, turn_evidence_uuid=tid, namespace=ns)
    proj = repo.create_evidence_projection(
        turn_evidence_uuid=tid, projection_uuid=_uid("proj"), name=f"ep-{tid}",
        session_id="s", user_id="u", namespace=ns)
    assert proj
    raw.execute("MATCH (p:Episodic {uuid: $u}) SET p.test_tag = $tag", params={"u": proj, "tag": tag})
    return client, proj


def test_verbatim_skip_receipt_is_no_output_until_revoked(test_neo4j_repo, repo, tag):
    """Fails if a revoked skip (back to PENDING) still reads no_output."""
    client, proj = _verbatim_world(test_neo4j_repo, repo, tag)
    started = _claim(repo, client)

    got = repo.mark_episode_verbatim_skipped(
        client, worker_id=WORKER, claim_started_at=started,
        coverage=_receipt("no_output", "verbatim_skipped"),
    )
    assert got == proj
    assert _outcome(test_neo4j_repo, client) == "no_output"

    test_neo4j_repo.execute(
        "MATCH (p:Episodic {uuid: $u}) SET p.processing_state = 'FAILED'", params={"u": proj})
    assert repo.reenable_verbatim_skips(projection_uuid=proj) == [client]

    assert _node(test_neo4j_repo, client)["processing_state"] == "PENDING"
    assert _outcome(test_neo4j_repo, client) == "stale"


def test_version_mismatch_reads_stale(test_neo4j_repo, repo, tag):
    """Fails if a receipt from another stage version is counted under the declared one."""
    ns = _uid("ns")
    uid = _ready_with_receipt(repo, test_neo4j_repo, tag, ns, _receipt("complete", version="1"))
    assert _outcome(test_neo4j_repo, uid, declared="1") == "complete"

    assert _outcome(test_neo4j_repo, uid, declared="2") == "stale"
    assert _census(test_neo4j_repo, ns, declared="2") == {"stale": 1}


def test_store_only_receipt_reads_no_output(test_neo4j_repo, repo, tag):
    """Fails if store-only READY stops carrying its receipt or maps to complete."""
    ns = _uid("ns")
    uid = _episode(test_neo4j_repo, tag, ns, extra="SET n.extraction_mode = $store_only")
    started = _claim(repo, uid)

    assert repo.mark_episode_store_only(
        uid, worker_id=WORKER, claim_started_at=started,
        coverage=_receipt("no_output", "store_only"),
    )

    assert _outcome(test_neo4j_repo, uid) == "no_output"
    assert _census(test_neo4j_repo, ns) == {"no_output": 1}
