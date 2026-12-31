"""Live proof that the replaced-value provenance lookup joins the RECALL-CANDIDATE uuid space.

Regression for the Step 7c uuid-space defect (plan menhir-scalar-view-enablement-sequence.md).
`suppressible_provenance` takes RECALL candidate uuids -- `:Entity` semantic-memory nodes recall
surfaced. The original query matched them against `TypedAssertion.episode_uuid` (an `:Episodic`
uuid): a DISJOINT space, so `... IN $uuids` returned zero rows. The fix bridges the candidate
`:Entity` to the typed-assertion log through the shared source episode
`(:Episodic)-[:MENTIONS]->(:Entity)` and returns the ENTITY uuid, so the rows stay in recall's
candidate space.

The offline suite cannot catch this: its FakeNeo4j routes cypher by substring and never interprets
the join, so it reported the wrong-space query as working. These tests run the REAL query against the
stood-up TEST instance (:7688) and assert the durable behavior a fake cannot -- deterministically
seeded (no LLM), so the graph is fixed and the outcome is exact.

Runs only with `--run-online`; the autouse `force_all_tests_onto_test_neo4j` fixture guarantees the
target is never prod.
"""

from __future__ import annotations

import uuid as uuidlib

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.retire_judge import _replaced_value_rows

OLD = "2026-07-01T00:00:00Z"
NOW = "2026-07-15T00:00:00Z"

_SEED = """
CREATE (self:Entity {uuid:$subj, group_id:$ns, name:'user'})
CREATE (staleEp:Episodic {uuid:$stale_ep, group_id:$ns, source:'chat_message'})
CREATE (currEp:Episodic  {uuid:$curr_ep,  group_id:$ns, source:'chat_message'})
// The recall candidates: consolidated :Entity value memories (a DISJOINT uuid space from episodes).
CREATE (staleMem:Entity {uuid:$stale_mem, group_id:$ns, name:'user owns 20 rare coins'})
CREATE (currMem:Entity  {uuid:$curr_mem,  group_id:$ns, name:'user owns 37 rare coins'})
CREATE (staleEp)-[:MENTIONS]->(staleMem)
CREATE (currEp)-[:MENTIONS]->(currMem)
// Two distinct grounded absolutes for the same slot (no SUPERSEDES edge: cross-episode replacement).
CREATE (staleA:TypedAssertion {namespace:$ns, binding_pending:false, operation:'absolute',
    episode_uuid:$stale_ep, subject_uuid:$subj, attribute:'owned', scope:'',
    value_kind:'count', unit:'', value_json:'20', evidence_tier:'user',
    subject_display:'user', stated_span:'I own 20 rare coins',
    valid_at: datetime($old), superseded:false})
CREATE (currA:TypedAssertion {namespace:$ns, binding_pending:false, operation:'absolute',
    episode_uuid:$curr_ep, subject_uuid:$subj, attribute:'owned', scope:'',
    value_kind:'count', unit:'', value_json:'37', evidence_tier:'user',
    subject_display:'user', stated_span:'I own 37 rare coins',
    valid_at: datetime($now), superseded:false})
// The sole current scalar_state View for the slot.
CREATE (v:Entity {view_kind:'scalar_state', view_subject_uuid:$subj, group_id:$ns,
    ss_attribute:'owned', ss_scope:'', ss_kind:'count', ss_unit:'', view_current:true,
    ss_value:'37', ss_display:'37', valid_at: datetime($now)})
"""


def _nominated(repo, namespace, ids):
    """The memories the retire judge nominates as the memory of a replaced value."""
    texts = {ids["stale_mem"]: "user owns 20 rare coins", ids["curr_mem"]: "user owns 37 rare coins"}
    rows = _replaced_value_rows(build_graph_backend(repo), namespace, texts)
    return {row["candidate_uuid"] for row in rows}


@pytest.fixture
def seeded(test_neo4j_repo):
    ns = f"va-{uuidlib.uuid4().hex[:8]}"
    ids = {
        "ns": ns,
        "subj": f"self-{uuidlib.uuid4().hex[:8]}",
        "stale_ep": f"ep-stale-{uuidlib.uuid4().hex[:8]}",
        "curr_ep": f"ep-curr-{uuidlib.uuid4().hex[:8]}",
        "stale_mem": f"mem-stale-{uuidlib.uuid4().hex[:8]}",
        "curr_mem": f"mem-curr-{uuidlib.uuid4().hex[:8]}",
    }
    test_neo4j_repo.execute(_SEED, {**ids, "old": OLD, "now": NOW})
    return test_neo4j_repo, ids


@pytest.mark.online
def test_candidate_entity_uuid_bridges_to_slot_via_source_episode(seeded):
    # THE fix: passing the recall candidate ENTITY uuid (not an episode uuid) surfaces exactly one
    # provenance row, keyed back in ENTITY space, with the authority value from the LATEST assertion.
    repo, ids = seeded
    rows = TypedAssertionRepository(repo).suppressible_provenance(
        namespace=ids["ns"], candidate_uuids=[ids["stale_mem"], ids["curr_mem"]]
    )
    by_cand = {r["candidate_uuid"]: r for r in rows}
    # stale candidate: its source episode grounds the stale absolute -> a suppressible row.
    assert ids["stale_mem"] in by_cand, rows
    r = by_cand[ids["stale_mem"]]
    assert r["candidate_uuid"] == ids["stale_mem"]          # entity space, NOT episode
    assert str(r["view_value"]) == "37" and str(r["stale_value"]) == "20"
    assert r["evidence_tier"] == "user"
    assert r["is_sole_current"] is True and r["view_current"] is True
    assert r["attribute"] == "owned" and r["value_kind"] == "count"


@pytest.mark.online
def test_episode_uuid_space_no_longer_matches(seeded):
    # Discriminator vs the OLD defect: the pre-fix query matched episode uuids. Passing an episode
    # uuid as a "candidate" must now surface NOTHING (candidates are entities, joined via MENTIONS).
    repo, ids = seeded
    rows = TypedAssertionRepository(repo).suppressible_provenance(
        namespace=ids["ns"], candidate_uuids=[ids["stale_ep"], ids["curr_ep"]]
    )
    assert rows == [], rows


@pytest.mark.online
def test_the_judge_nominates_the_stale_memory_and_not_the_current_one(seeded):
    # The lookup returns a row for both memories; the judge keeps only the one whose value was replaced.
    repo, ids = seeded
    rows = TypedAssertionRepository(repo).suppressible_provenance(
        namespace=ids["ns"], candidate_uuids=[ids["stale_mem"], ids["curr_mem"]]
    )
    assert {row["candidate_uuid"] for row in rows} == {ids["stale_mem"], ids["curr_mem"]}
    assert _nominated(repo, ids["ns"], ids) == {ids["stale_mem"]}


@pytest.mark.parametrize("namespace", ["default", "", "team"])
def test_suppression_scopes_both_assertions_and_the_view(namespace: str) -> None:
    from unittest.mock import Mock

    store = Mock()
    store.execute.return_value = []
    TypedAssertionRepository(store).suppressible_provenance(namespace=namespace, candidate_uuids=["n"])
    query = store.execute.call_args.args[0]
    params = store.execute.call_args.kwargs["params"]
    expected = {"team"} if namespace == "team" else {"", "default"}
    assert set(params["tenant_namespaces"]) == expected
    for field in ("c.namespace", "a.namespace", "v.group_id"):
        assert f"{field} IN $tenant_namespaces" in query


@pytest.mark.online
@pytest.mark.parametrize("legacy", ["staleA.namespace", "currA.namespace", "v.group_id"])
def test_mixed_default_spellings_nominate_only_the_stale_memory(test_neo4j_repo, legacy):
    """#1277: any one of the three records can predate namespace normalization."""
    ids = {key: uuidlib.uuid4().hex for key in ("subj", "stale_ep", "curr_ep", "stale_mem", "curr_mem")}
    test_neo4j_repo.execute(
        _SEED + f"\nSET {legacy} = ''", {**ids, "ns": "default", "old": OLD, "now": NOW},
    )
    candidates = [ids["stale_mem"], ids["curr_mem"]]
    repo = TypedAssertionRepository(test_neo4j_repo)
    for namespace in ("default", ""):
        assert _nominated(test_neo4j_repo, namespace, ids) == {ids["stale_mem"]}
    assert repo.suppressible_provenance(namespace="other", candidate_uuids=candidates) == []
