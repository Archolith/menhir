"""Online tests for GitHub #883: the anchored self survives a derived cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.derived_rederive import run_derived_rederive
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator

pytestmark = [pytest.mark.online]

SECRET = "the self summary secret is teal-883"
_OTHER_EPISODE = "an unrelated episode"


@pytest.fixture(params=["neo4j", "falkor"])
def erasure_repo(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        repo = FalkorLiteRepository(tmp_path / "keep-self.rdb")
        try:
            yield repo
        finally:
            repo.close()


class _NoSourceLlm:
    async def rederive_from_sources(self, **kwargs):
        raise AssertionError("the self entity has no remaining sources")


def _coordinator(repo, tmp_path: Path):
    adapter = MemoryGraphAdapter(neo4j=repo)
    db = tmp_path / "keep-self.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return adapter, coord, db


def _seed(repo, namespace: str, tag: str) -> dict[str, str]:
    ids = {
        "ns": namespace,
        "tag": tag,
        "memory": f"{tag}-memory",
        "self_uuid": self_uuid_for_namespace(namespace),
        "assertion": f"{tag}-assertion",
        "source_key": f"{tag}-source-key",
    }
    repo.execute(
        """
        CREATE (m:Episodic {uuid:$memory, namespace:$ns, group_id:$g, content:'erase me',
                            processing_state:'READY'})
        CREATE (s:Entity {uuid:$self_uuid, name:'user', namespace:$ns, group_id:$g,
                          is_self:true, entity_role:'self', summary:$secret})
        CREATE (a:TypedAssertion {assertion_id:$assertion, source_key:$source_key,
                                  subject_uuid:$self_uuid, episode_uuid:$other_ep, namespace:$ns,
                                  attribute:'favourite_colour', value_json:'"teal"',
                                  superseded:false, binding_pending:false,
                                  activation_pending:false})
        CREATE (m)-[:MENTIONS]->(s)
        CREATE (s)-[:HAS_ASSERTION]->(a)
        """,
        params={
            **ids,
            "g": namespace_to_group_id(namespace),
            "secret": SECRET,
            "other_ep": _OTHER_EPISODE,
        },
    )
    return ids


def _self_row(repo, self_uuid: str) -> dict | None:
    rows = repo.execute(
        "MATCH (e:Entity {uuid:$u}) RETURN e.uuid AS uuid, e.summary AS summary, "
        "e.rederive_pending AS pending",
        params={"u": self_uuid},
    )
    return dict(rows[0]) if rows else None


def _assertion_edges(repo, self_uuid: str, assertion: str) -> int:
    rows = repo.execute(
        "MATCH (:Entity {uuid:$self_uuid})-[:HAS_ASSERTION]->(a:TypedAssertion "
        "{assertion_id:$assertion}) RETURN count(a) AS c",
        params={"self_uuid": self_uuid, "assertion": assertion},
    )
    return int(rows[0]["c"]) if rows else 0


def _denylist_count(db: Path, subject_value: str) -> int:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM erased_subject_denylist WHERE subject_value = ?",
                (subject_value,),
            ).fetchone()[0]
        )


@pytest.mark.parametrize("force_deletable", [False, True], ids=["normal", "prepared-deletable"])
def test_the_anchored_self_survives_erase_is_scrubbed_and_rederives(
    erasure_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_deletable: bool
) -> None:
    repo = erasure_repo
    namespace = f"keep-self-{_id()}"
    ids = _seed(repo, namespace, namespace)
    adapter, coord, db = _coordinator(repo, tmp_path)
    preview = adapter.erasure_derived_preview([ids["memory"]])
    assert ids["self_uuid"] in preview["entities_flag"]
    assert ids["self_uuid"] not in preview["entities_delete"]
    if force_deletable:
        real_preview = adapter.erasure_derived_preview

        def older_build_preview(erased_uuids, *, twin_found=None):
            out = dict(real_preview(erased_uuids, twin_found=twin_found))
            out["entities_delete"] = list(dict.fromkeys([*out["entities_delete"], ids["self_uuid"]]))
            return out

        monkeypatch.setattr(adapter, "erasure_derived_preview", older_build_preview)

    outcome = coord.erase_memory(ids["memory"])

    assert outcome["reason"] == ERASED, outcome
    row = _self_row(repo, ids["self_uuid"])
    assert row is not None, "the anchored self entity was deleted by the erase"
    assert _assertion_edges(repo, ids["self_uuid"], ids["assertion"]) == 1
    assert SECRET not in str(row["summary"] or "")
    assert _denylist_count(db, ids["self_uuid"]) == 0, (
        "the surviving self uuid was left in the erase denylist"
    )

    asyncio.run(run_derived_rederive(adapter, _NoSourceLlm(), limit=50))

    row = _self_row(repo, ids["self_uuid"])
    assert row is not None
    assert not row["pending"], "the rederive job did not clear the self's pending flag"
    assert adapter.fetch_profile_entity(node_uuid=ids["self_uuid"], namespace=namespace) is not None


def test_replayed_legacy_prepared_erase_keeps_the_self_and_releases_its_denylist(
    erasure_repo, tmp_path: Path
) -> None:
    """Counterexample 3: an older build PREPARED an erase with the self uuid fenced as
    deletable and recorded as DERIVED_UUID. Replay must keep the self node and its
    HAS_ASSERTION edge, finish, and release the self uuid from the denylist."""
    repo = erasure_repo
    namespace = f"keep-self-{_id()}"
    ids = _seed(repo, namespace, namespace)
    adapter, coord, db = _coordinator(repo, tmp_path)
    op_id = f"legacy-self-{_id()}"
    request = json.dumps(
        {
            "targets": [ids["memory"]],
            "fence_uuids": [ids["self_uuid"]],
            "namespace": None,
            "caller_namespace": None,
            "namespace_keys": [namespace],
        }
    )
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json=request,
            target_uuid=ids["memory"],
            op_id=op_id,
            conn=conn,
        )
        coord.subjects.record_subjects(
            op_id,
            [("NODE_UUID", ids["memory"]), ("DERIVED_UUID", ids["self_uuid"])],
            conn=conn,
        )
    assert _denylist_count(db, ids["self_uuid"]) == 1

    outcome, _diag = coord.replay_prepared_row(
        {"op_id": op_id}, owner_token=oo.process_owner_token()
    )

    assert outcome == "REPLAYED", outcome
    assert adapter.live_node_uuids([ids["memory"]]) == set()
    assert _self_row(repo, ids["self_uuid"]) is not None, "replay deleted the anchored self"
    assert _assertion_edges(repo, ids["self_uuid"], ids["assertion"]) == 1
    assert _denylist_count(db, ids["self_uuid"]) == 0, (
        "the self uuid was left in the erase denylist after replay"
    )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        state = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()[0]
    assert state == "COMMITTED"


def test_preview_flags_an_entity_kept_by_another_memorys_fact(erasure_repo, tmp_path: Path) -> None:
    """FalkorDB returned null for ``shared_fact > 0 OR count(other) > 0``, so an entity that only
    another memory's fact keeps was listed as deletable."""
    repo = erasure_repo
    tag = f"keep-fact-{_id()}"
    repo.execute(
        """
        CREATE (m:Episodic {uuid:$memory, processing_state:'READY'})
        CREATE (a:Entity {uuid:$kept, name:'kept'})
        CREATE (b:Entity {uuid:$peer, name:'peer'})
        CREATE (m)-[:MENTIONS]->(a)
        CREATE (a)-[:RELATES_TO {uuid:$fact, fact:'a knows b', episodes:[$other_ep]}]->(b)
        """,
        params={
            "memory": f"{tag}-memory",
            "kept": f"{tag}-kept",
            "peer": f"{tag}-peer",
            "fact": f"{tag}-fact",
            "other_ep": f"{tag}-other",
        },
    )
    adapter, _coord, _db = _coordinator(repo, tmp_path)

    preview = adapter.erasure_derived_preview([f"{tag}-memory"])

    assert preview["entities_flag"] == [f"{tag}-kept"]
    assert preview["entities_delete"] == []


def _id() -> str:
    return uuidlib.uuid4().hex[:10]
