"""The write admission on a real graph (ADR 0028 decision 1), both engines.

Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test ``FalkorLiteRepository``. Each
case checks whether ``work`` wrote and what the graph holds afterwards.
"""

from __future__ import annotations

import uuid as uuidlib
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.candidate_write import build_candidate_write
from menhir.domain.erased_keys import INGEST_KEY, TURN_KEY, erased_record_key
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.candidate_write_repository import write_approved_candidate
from menhir.infrastructure.consolidation_queries_resolve import ConflictResolveMixin
from menhir.infrastructure.erasure_fence import release_memory, seal_namespace
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import (
    NEW_TEXT,
    CopyFenced,
    execute_copy_fenced,
    read_copy_epoch,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator

pytestmark = [pytest.mark.online]


#: ``admit`` reads the namespace's epoch itself; ``None`` stays a value under test.
_CURRENT = object()


class _Rig:
    def __init__(self, repo: Any, engine: str, tmp_path: Path) -> None:
        self.repo = repo
        self.engine = engine
        self.tmp_path = tmp_path
        self.ns = f"admit-{uuidlib.uuid4().hex[:8]}"

    def item(self, name: str, **props: Any) -> str:
        uuid = f"{self.ns}-{name}"
        self.repo.execute(
            "CREATE (n:Entity {uuid: $u, name: $u, content: $c, namespace: $ns, group_id: $ns, "
            "scope: 'PERSISTENT', freshness: 'ACTIVE'})",
            params={"u": uuid, "c": f"text of {name}", "ns": self.ns},
        )
        for key, value in props.items():
            self.repo.execute(
                f"MATCH (n:Entity {{uuid: $u}}) SET n.{key} = $v", params={"u": uuid, "v": value}
            )
        return uuid

    def flag(self, uuid: str) -> None:
        self.repo.execute(
            "MATCH (n:Entity {uuid: $u}) SET n.rederive_pending = true", params={"u": uuid}
        )

    def mark(self, uuid: str) -> None:
        self.repo.execute(
            "CREATE (:ErasureMarker {namespace_key: $ns, subject_uuid: $u, op_id: 'op'})",
            params={"ns": self.ns, "u": uuid},
        )

    def record(self, key_type: str, stored: str) -> None:
        self.repo.execute(
            "CREATE (:ErasedRetryKey {record_key: $r, key_type: $t, namespace_key: $ns})",
            params={"r": erased_record_key(key_type, stored), "t": key_type, "ns": self.ns},
        )

    def admit(self, epoch: Any = _CURRENT, sources: Any = (), **kwargs: Any) -> Any:
        def work(tx: Any) -> str:
            tx.execute(
                "CREATE (p:CopyProbe {ns: $ns, text: 'erasable text'})", {"ns": self.ns}
            )
            return "done"

        if epoch is _CURRENT:
            epoch = read_copy_epoch(self.repo, self.ns)
        return execute_copy_fenced(self.repo, self.ns, epoch, sources, work, **kwargs)

    def count(self, label: str) -> int:
        rows = self.repo.execute(
            f"MATCH (n:{label}) WHERE n.ns = $ns RETURN count(n) AS c", params={"ns": self.ns}
        )
        return int(rows[0]["c"])

    def refused(self, reason: str, *args: Any, **kwargs: Any) -> None:
        before = self.count("CopyProbe")
        with pytest.raises(CopyFenced) as exc:
            self.admit(*args, **kwargs)
        assert exc.value.reason == reason
        assert self.count("CopyProbe") == before

    def resolve(self, action: str, **kwargs: Any) -> dict[str, Any]:
        if self.engine == "neo4j":
            from menhir.infrastructure.consolidation_queries import (
                ConsolidationRepository,
            )

            repo: ConflictResolveMixin = ConsolidationRepository(self.repo)
        else:
            from menhir.infrastructure.falkor_backend.consolidation import (
                FalkorConsolidationRepository,
            )

            repo = FalkorConsolidationRepository(self.repo)
        return repo.resolve_conflict_group(
            f"{self.ns}-group", action, namespace=self.ns, **kwargs
        )

    def members(self) -> dict[str, tuple[Any, Any]]:
        rows = self.repo.execute(
            "MATCH (n:Entity) WHERE n.namespace = $ns "
            "RETURN n.uuid AS u, n.content AS c, n.conflict_group_id AS g",
            params={"ns": self.ns},
        )
        return {r["u"]: (r["c"], r["g"]) for r in rows}


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path):
    if request.param == "neo4j":
        repo = request.getfixturevalue("test_neo4j_repo")
        yield _Rig(repo, "neo4j", tmp_path)
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "admit.rdb", database="menhir_admit_test")
    try:
        yield _Rig(repo, "falkor", tmp_path)
    finally:
        repo.close(force=True)


def test_flagged_sources_and_targets_are_refused_and_anchors_are_not(rig) -> None:
    flagged, clean = rig.item("flagged"), rig.item("clean")
    rig.flag(flagged)

    rig.refused("source_rederive_pending", sources=[clean, flagged])
    rig.refused("source_rederive_pending", key_from_uuid=flagged)
    assert rig.admit(sources=[clean], anchor_uuids=[flagged]) == "done"
    assert rig.admit(sources=[flagged], repairs_flagged=True) == "done"
    assert rig.count("CopyProbe") == 2


def test_a_marker_refuses_anchors_and_the_repair_job(rig) -> None:
    marked = rig.item("marked")
    rig.mark(marked)

    rig.refused("source_marked", anchor_uuids=[marked])
    rig.refused("source_marked", sources=[marked], repairs_flagged=True)


@pytest.mark.parametrize("epoch", [None, True, "0"])
def test_a_bad_epoch_takes_no_lock_and_writes_nothing(rig, epoch) -> None:
    with pytest.raises(TypeError):
        rig.admit(epoch)
    fences = rig.repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) RETURN count(f) AS c",
        params={"ns": rig.ns},
    )
    assert int(fences[0]["c"]) == 0 and rig.count("CopyProbe") == 0


@pytest.mark.parametrize("key_type,other", [(TURN_KEY, INGEST_KEY), (INGEST_KEY, TURN_KEY)])
def test_a_recorded_retry_key_is_refused_for_its_own_type_only(rig, key_type, other) -> None:
    rig.record(key_type, f"{rig.ns}-key")

    rig.refused("retry_key_erased", NEW_TEXT, retry_keys=[(key_type, f"{rig.ns}-key")])
    assert rig.admit(NEW_TEXT, retry_keys=[(other, f"{rig.ns}-key")]) == "done"
    assert rig.count("CopyProbe") == 1


def test_a_running_erase_refuses_new_text_and_recorded_keys(rig) -> None:
    assert rig.admit(NEW_TEXT) == "done"
    rig.record(INGEST_KEY, f"{rig.ns}-key")
    seal_namespace(rig.repo, f"{rig.ns}-op", rig.ns)
    try:
        rig.refused("erasing_ops", NEW_TEXT)
        rig.refused("erasing_ops", retry_keys=[(INGEST_KEY, f"{rig.ns}-key")])
    finally:
        release_memory(rig.repo, f"{rig.ns}-op")
    assert rig.count("CopyProbe") == 1


def test_a_retry_after_a_real_namespace_erase_stores_no_text(rig) -> None:
    key = f"{rig.ns}-ingest"
    rig.repo.execute(
        "CREATE (n:Episodic {uuid: $u, name: $u, content: 'erasable text', "
        "processing_state: 'DONE', namespace: $ns, group_id: $ns, ingest_key: $k})",
        params={"u": f"{rig.ns}-episode", "ns": rig.ns, "k": key},
    )
    db = rig.tmp_path / "admission.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    coordinator = ErasureCoordinator(
        graph_adapter=MemoryGraphAdapter(neo4j=rig.repo),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    assert coordinator.erase_namespace(rig.ns)["reason"] == "erased"

    rig.refused("retry_key_erased", NEW_TEXT, retry_keys=[(INGEST_KEY, key)])
    left = rig.repo.execute(
        "MATCH (n) WHERE n.content = 'erasable text' OR n.text = 'erasable text' "
        "RETURN count(n) AS c"
    )
    assert int(left[0]["c"]) == 0


def _approval_write(candidate: str, ns: str, subject: str) -> Any:
    structured = parse_structured_candidate({
        "entity_uuid": subject,
        "rows": [{
            "attribute": "seats", "value_kind": "count", "unit": "", "operation": "absolute",
            "scope": "", "value": 6, "at": "2023-05-20T00:00:00+00:00",
            "quote": "Apollo Service seats 6",
        }],
    })
    return build_candidate_write(
        candidate_uuid=candidate, namespace=ns, structured=structured, subject_uuid=subject,
        subject_display="Apollo Service", tier="user",
        fallback_valid_at="2023-01-01T00:00:00+00:00", learned_at="2023-05-20T00:00:00+00:00",
    )


def _approve(rig: _Rig, name: str, subject: str, *, epoch: int | None) -> dict[str, Any]:
    stored = {} if epoch is None else {"approval_erasure_epoch": epoch}
    candidate = rig.item(
        name, scope="CANDIDATE", approval_state="binding", approval_token="token",
        approval_subject_uuid=subject, **stored,
    )
    result = write_approved_candidate(
        rig.repo, candidate_uuid=candidate, approval_token="token", namespace=rig.ns,
        subject_uuid=subject, write=_approval_write(candidate, rig.ns, subject), read_epoch=epoch,
    )
    state = rig.repo.execute(
        "MATCH (c:Entity {uuid: $u}) RETURN c.approval_state AS s", params={"u": candidate}
    )[0]["s"]
    turns = rig.repo.execute(
        "MATCH (t:TurnEvidence {session_id: $s}) RETURN count(t) AS c",
        params={"s": f"candidate:{candidate}"},
    )[0]["c"]
    assert (state, int(turns)) == (("done", 1) if result["status"] == "written" else ("binding", 0))
    return result


def test_an_approval_takes_its_subject_as_an_anchor(rig) -> None:
    flagged, marked = rig.item("subject"), rig.item("marked-subject")
    rig.flag(flagged)
    rig.mark(marked)

    assert _approve(rig, "c1", flagged, epoch=0)["status"] == "written"
    assert _approve(rig, "c2", marked, epoch=0) == {"status": "fenced", "reason": "source_marked"}
    assert _approve(rig, "c3", flagged, epoch=None) == {"status": "not_written"}


def _group(rig: _Rig) -> list[str]:
    group = {"conflict_group_id": f"{rig.ns}-group", "conflict_status": "unresolved"}
    return [rig.item(name, **group) for name in ("keep", "removed", "bystander")]


@pytest.mark.parametrize("flagged", [0, 1], ids=["keep", "removed"])
def test_a_resolve_is_refused_for_a_flagged_text_member_but_keep_both_works(rig, flagged) -> None:
    keep, removed, _ = members = _group(rig)
    rig.flag(members[flagged])
    before = rig.members()

    # Each engine raises its own refusal type; both are ValueErrors with the same code.
    with pytest.raises(ValueError, match="erasure_fence.*keep_both still works"):
        rig.resolve("replace", keep_uuid=keep, remove_uuid=removed)
    assert rig.members() == before

    assert rig.resolve("keep_both")["resolved"] == 3
    assert {g for _, g in rig.members().values()} == {None}


def test_a_resolve_is_refused_for_a_marked_bystander(rig) -> None:
    keep, removed, bystander = _group(rig)
    rig.mark(bystander)
    before = rig.members()

    with pytest.raises(ValueError, match="erasure_fence.*source_marked"):
        rig.resolve("replace", keep_uuid=keep, remove_uuid=removed)

    assert rig.members() == before


def test_a_resolve_allows_a_flagged_bystander(rig) -> None:
    keep, removed, bystander = _group(rig)
    rig.flag(bystander)

    result = rig.resolve("replace", keep_uuid=keep, remove_uuid=removed)

    assert result["removed_uuids"] == [removed]
    assert "text of removed" in rig.members()[keep][0]
    assert rig.members()[bystander] == ("text of bystander", None)
