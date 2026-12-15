"""Namespace erase removes legacy rows and DerivedRederiveRepair nodes, spares other namespaces.

Dual-backend online pattern of test_falkor_operation_matrix_parity.py; calls
delete_namespace_with_scalar_cascade/count_namespace like test_namespace_erase_subordinates.py.
Legacy rows are namespace NULL/'' (default scope per tenant_scope_cypher/silo-key semantics).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.neo4j import Neo4jRepository


@pytest.fixture(params=["neo4j", "falkor"])
def matrix_store(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"falkordblite not installed on this host: {exc}")
    repo = FalkorLiteRepository(tmp_path / "nserase-legacy.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _exists_uuid(repo: Any, uid: str) -> bool:
    rows = repo.execute("MATCH (n) WHERE n.uuid = $u RETURN count(n) AS c", params={"u": uid})
    return int(rows[0]["c"]) > 0


def _exists_rr(repo: Any, key: str) -> bool:
    rows = repo.execute(
        "MATCH (rr:DerivedRederiveRepair) WHERE rr.repair_key = $k RETURN count(rr) AS c",
        params={"k": key},
    )
    return int(rows[0]["c"]) > 0


def _cleanup(repo: Any, tag: str, ns: str) -> None:
    repo.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})
    repo.execute(
        "MATCH (r:ScalarProjectionRepair) WHERE r.operation_id CONTAINS $t DETACH DELETE r",
        params={"t": tag},
    )
    if ns != "default":
        repo.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key = $ns DETACH DELETE f",
            params={"ns": ns},
        )


@pytest.mark.online
def test_erase_named_ns_removes_repairs_keeps_other_and_head_with_null_sibling(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    repo = matrix_store
    backend = build_graph_backend(repo)
    tag = f"test-nslegacy-{uuid4()}"
    ns_a, ns_b, gid = f"{tag}-ns-a", f"{tag}-ns-b", f"{tag}-gid"
    rr_a, rr_b = f"{tag}-rr-a", f"{tag}-rr-b"
    head, ev_a, ev_null, ev_b = (f"{tag}-{k}" for k in ("head", "ev-a", "ev-null", "ev-b"))
    try:
        repo.execute(
            """
            CREATE (:DerivedRederiveRepair {repair_key:$rra, namespace:$nsa, test_tag:$tag})
            CREATE (:DerivedRederiveRepair {repair_key:$rrb, namespace:$nsb, test_tag:$tag})
            CREATE (h:TypedEventAssertionHead {uuid:$head, test_tag:$tag})
            CREATE (h)-[:HAS_VERSION]->(:TypedEventAssertion {uuid:$eva, namespace:$nsa, test_tag:$tag})
            CREATE (h)-[:HAS_VERSION]->(:TypedEventAssertion {uuid:$evn, test_tag:$tag})
            CREATE (h)-[:HAS_VERSION]->(:TypedEventAssertion {uuid:$evb, namespace:$nsb, test_tag:$tag})
            """,
            params={"rra": rr_a, "rrb": rr_b, "nsa": ns_a, "nsb": ns_b, "tag": tag,
                    "head": head, "eva": ev_a, "evn": ev_null, "evb": ev_b},
        )
        counted = backend.count_namespace(gid, namespace=ns_a)
        result = MemoryQueryRepository(repo).delete_namespace_with_scalar_cascade(
            gid, ns_a, operation_id=f"op-{tag}"
        )
        assert counted == result["deleted"] == 2  # rr_a + ev_a; head kept (NULL + ns-b siblings)
        assert _exists_rr(repo, rr_a) is False
        assert _exists_rr(repo, rr_b) is True
        assert _exists_uuid(repo, head) is True
        assert _exists_uuid(repo, ev_a) is False
        assert _exists_uuid(repo, ev_null) is True
        assert _exists_uuid(repo, ev_b) is True
    finally:
        _cleanup(repo, tag, ns_a)
        _cleanup(repo, tag, ns_b)


@pytest.mark.online
def test_default_erase_removes_null_and_empty_legacy_rows_keeps_other(
    matrix_store: Neo4jRepository | FalkorLiteRepository,
) -> None:
    repo = matrix_store
    backend = build_graph_backend(repo)
    tag = f"test-nslegacy-def-{uuid4()}"
    ns_b, gid = f"{tag}-ns-b", f"{tag}-gid"
    ep_null, ep_empty, ep_b = f"{tag}-ep-null", f"{tag}-ep-empty", f"{tag}-ep-b"
    ta_null, ta_empty, ta_b = f"{tag}-ta-null", f"{tag}-ta-empty", f"{tag}-ta-b"
    rr_def, rr_b = f"{tag}-rr-def", f"{tag}-rr-b"
    try:
        repo.execute(
            """
            CREATE (:Episodic {uuid:$epn, test_tag:$tag})
            CREATE (:Episodic {uuid:$epe, namespace:'', test_tag:$tag})
            CREATE (:Episodic {uuid:$epb, namespace:$nsb, group_id:$nsb, test_tag:$tag})
            CREATE (:TypedAssertion {assertion_id:$tan, test_tag:$tag})
            CREATE (:TypedAssertion {assertion_id:$tae, namespace:'', test_tag:$tag})
            CREATE (:TypedAssertion {assertion_id:$tab, namespace:$nsb, test_tag:$tag})
            CREATE (:DerivedRederiveRepair {repair_key:$rrd, namespace:'default', test_tag:$tag})
            CREATE (:DerivedRederiveRepair {repair_key:$rrb, namespace:$nsb, test_tag:$tag})
            """,
            params={"epn": ep_null, "epe": ep_empty, "epb": ep_b, "tan": ta_null,
                    "tae": ta_empty, "tab": ta_b, "rrd": rr_def, "rrb": rr_b,
                    "nsb": ns_b, "tag": tag},
        )
        counted = backend.count_namespace(gid, namespace="default")
        result = MemoryQueryRepository(repo).delete_namespace_with_scalar_cascade(
            gid, "default", operation_id=f"op-{tag}"
        )
        assert counted == result["deleted"] == 5
        for uid in (ep_null, ep_empty):
            assert _exists_uuid(repo, uid) is False, uid
        assert _exists_uuid(repo, ep_b) is True
        assert _exists_rr(repo, rr_def) is False
        assert _exists_rr(repo, rr_b) is True
        rows = repo.execute(
            "MATCH (a:TypedAssertion) WHERE a.assertion_id IN $ids RETURN count(a) AS c",
            params={"ids": [ta_null, ta_empty]},
        )
        assert int(rows[0]["c"]) == 0
        rows = repo.execute(
            "MATCH (a:TypedAssertion) WHERE a.assertion_id = $id RETURN count(a) AS c",
            params={"id": ta_b},
        )
        assert int(rows[0]["c"]) == 1
    finally:
        _cleanup(repo, tag, ns_b)
