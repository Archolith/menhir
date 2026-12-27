"""The typed assertion record statement, executed on both engines (#1507).

The other tests of ``_record_cypher`` look for substrings, which a wrong clause order or a wrong
FOREACH scope survives. The erase tests go through ``record_assertion``, whose write admission
refuses a marked source before the statement runs, so they cannot see the statement's own gates.
The gate tests here switch the admission off to reach them.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure import typed_assertion_write_repository as write_repository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

pytestmark = pytest.mark.online

_LABELS = ("TypedAssertionHead", "TypedAssertion", "TypedReadMarker")


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "typed-assertion-record.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def case(store: Any) -> SimpleNamespace:
    """One subject and one user turn in a fresh namespace."""
    tag = uuidlib.uuid4().hex[:8]
    ns = f"tar-{tag}"
    adapter = MemoryGraphAdapter(store)
    turn = adapter.record_turn_evidence(
        text="I own 37 coins", role="user", namespace=ns)["turn_id"]
    subject = f"subject-{tag}"
    _entity(store, subject, ns)
    claim = TypedAssertion(
        subject_uuid=subject, subject_display="my coins", attribute="owned", scope="",
        value_kind="count", unit="", operation="absolute", value=37,
        stated_span="I own 37 coins", span_start=0, span_end=14, episode_uuid=turn,
        valid_at="2026-07-20T00:00:00+00:00", learned_at="2026-07-20T00:00:00+00:00",
        evidence_tier="agent", perceiver_version="v1", namespace=ns,
    )
    return SimpleNamespace(
        store=store, ns=ns, turn=turn, subject=subject, claim=claim,
        repo=TypedAssertionRepository(store))


@pytest.fixture
def statement_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the record statement without the admission checks around it."""

    def unchecked(store: Any, _key: Any, _epoch: Any, _sources: Any, work: Any) -> Any:
        return work(store)

    monkeypatch.setattr(write_repository, "execute_copy_fenced", unchecked)


def _entity(store: Any, uuid: str, ns: str) -> None:
    store.execute(
        "CREATE (:Entity {uuid: $u, name: $u, namespace: $ns, group_id: $ns})",
        params={"u": uuid, "ns": ns})


def _record(case: SimpleNamespace, claim: TypedAssertion) -> dict[str, Any]:
    return case.repo.record_assertion(claim, read_epoch=0)


def _versions(case: SimpleNamespace) -> dict[str, dict[str, Any]]:
    """Every stored version of the claim, by assertion id."""
    rows = case.store.execute(
        "MATCH (a:TypedAssertion {source_key: $sk}) "
        "RETURN a.assertion_id AS id, a.superseded AS superseded, a.superseded_by AS replaced_by, "
        "a.expired_at IS NOT NULL AS ended, a.evidence_tier AS tier",
        params={"sk": case.claim.source_key})
    return {str(r["id"]): r for r in rows}


def _current(case: SimpleNamespace) -> list[str]:
    rows = case.store.execute(
        "MATCH (:TypedAssertionHead {source_key: $sk})-[:CURRENT]->(a:TypedAssertion) "
        "RETURN a.assertion_id AS id",
        params={"sk": case.claim.source_key})
    return [str(r["id"]) for r in rows]


def _replacements(case: SimpleNamespace) -> list[tuple[str, str]]:
    rows = case.store.execute(
        "MATCH (a:TypedAssertion {source_key: $sk})-[:SUPERSEDES]->(b:TypedAssertion) "
        "RETURN a.assertion_id AS newer, b.assertion_id AS older",
        params={"sk": case.claim.source_key})
    return [(str(r["newer"]), str(r["older"])) for r in rows]


def _owners(case: SimpleNamespace, assertion_id: str) -> list[str]:
    rows = case.store.execute(
        "MATCH (n:Entity)-[:HAS_ASSERTION]->(a:TypedAssertion {assertion_id: $id}) "
        "RETURN n.uuid AS uuid",
        params={"id": assertion_id})
    return [str(r["uuid"]) for r in rows]


def _counts(case: SimpleNamespace) -> dict[str, int]:
    return {
        label: int(case.store.execute(f"MATCH (n:{label}) RETURN count(n) AS c")[0]["c"])
        for label in _LABELS
    }


def _mark_erased(case: SimpleNamespace) -> None:
    case.store.execute(
        "CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": case.turn})


def _block_reread(case: SimpleNamespace) -> None:
    case.store.execute(
        "MATCH (t:TurnEvidence {turn_id: $u}) SET t.claim_reread_blocked = true",
        params={"u": case.turn})


@pytest.mark.parametrize("block", [_mark_erased, _block_reread])
def test_the_statement_writes_nothing_for_a_blocked_source(
    case: SimpleNamespace, statement_only: None, block: Any
) -> None:
    block(case)
    with pytest.raises(CopyFenced) as refused:
        _record(case, case.claim)
    assert refused.value.reason == "source_marked"
    assert _counts(case) == dict.fromkeys(_LABELS, 0)


def test_the_statement_writes_for_an_open_source(
    case: SimpleNamespace, statement_only: None
) -> None:
    # The control: without a mark the same call stores the claim, so the refusals are the gates'.
    # The marker of another source must not matter.
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": case.subject})
    written = _record(case, case.claim)
    assert written["created"] and not written["binding_pending"]
    assert _current(case) == [written["assertion_id"]]
    assert _counts(case) == dict.fromkeys(_LABELS, 1)


def test_an_erased_source_cannot_change_a_stored_assertion(
    case: SimpleNamespace, statement_only: None
) -> None:
    first = _record(case, case.claim)["assertion_id"]
    _mark_erased(case)
    for change in (
        replace(case.claim, evidence_tier="user"),
        replace(case.claim, value=40, perceiver_version="v2"),
    ):
        with pytest.raises(CopyFenced):
            _record(case, change)
    assert _current(case) == [first]
    versions = _versions(case)
    assert list(versions) == [first]
    assert versions[first]["tier"] == "agent"


def test_a_blocked_reread_still_accepts_the_stored_claim(
    case: SimpleNamespace, statement_only: None
) -> None:
    first = _record(case, case.claim)["assertion_id"]
    _block_reread(case)
    again = _record(case, replace(case.claim, evidence_tier="user"))
    assert again["assertion_id"] == first and not again["created"]
    with pytest.raises(CopyFenced):
        _record(case, replace(case.claim, value=40, perceiver_version="v2"))
    assert list(_versions(case)) == [first]


def test_a_newer_version_replaces_the_current_one(case: SimpleNamespace) -> None:
    old = _record(case, case.claim)["assertion_id"]
    written = _record(case, replace(case.claim, value=40, perceiver_version="v2"))
    new = written["assertion_id"]
    assert written["created"] and written["superseded_prior"]
    assert _current(case) == [new]
    assert _replacements(case) == [(new, old)]
    versions = _versions(case)
    assert set(versions) == {old, new}
    assert versions[old]["superseded"] is True and versions[old]["ended"] is True
    assert versions[old]["replaced_by"] == new
    assert versions[new]["superseded"] is False and versions[new]["ended"] is False
    assert _owners(case, new) == [case.subject]


@pytest.mark.parametrize("version", ["v2", "v1"])
def test_another_value_from_no_newer_version_is_kept_but_not_current(
    case: SimpleNamespace, version: str
) -> None:
    first = _record(case, replace(case.claim, perceiver_version="v2"))["assertion_id"]
    written = _record(case, replace(case.claim, value=40, perceiver_version=version))
    other = written["assertion_id"]
    assert written["created"] and not written["superseded_prior"]
    assert _current(case) == [first]
    assert _replacements(case) == []
    versions = _versions(case)
    assert versions[first]["superseded"] is False and versions[first]["ended"] is False
    assert versions[other]["superseded"] is True


def test_writing_a_claim_again_only_raises_its_evidence_tier(case: SimpleNamespace) -> None:
    first = _record(case, case.claim)["assertion_id"]
    for tier, stored in (("user", "user"), ("agent", "user")):
        again = _record(case, replace(case.claim, evidence_tier=tier))
        assert again["assertion_id"] == first
        assert not again["created"] and not again["superseded_prior"]
        assert _current(case) == [first]
        versions = _versions(case)
        assert list(versions) == [first]
        assert versions[first]["tier"] == stored
        assert versions[first]["superseded"] is False


def test_a_newer_version_for_another_subject_does_not_take_the_claim(
    case: SimpleNamespace,
) -> None:
    first = _record(case, case.claim)["assertion_id"]
    other_subject = f"other-{case.subject}"
    _entity(case.store, other_subject, case.ns)
    written = _record(case, replace(
        case.claim, subject_uuid=other_subject, value=40, perceiver_version="v2"))
    assert written["binding_mismatch"] and not written["superseded_prior"]
    assert _current(case) == [first]
    assert _replacements(case) == []
    assert _versions(case)[first]["superseded"] is False
    assert _owners(case, first) == [case.subject]
    assert _owners(case, written["assertion_id"]) == []
