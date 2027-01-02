"""Erasing any copy of an approved suggestion's evidence erases the suggestion too, on both engines.

Real adapter, ErasureCoordinator, candidate add/approve/reject and episode intake. Only the
enrichment queue and the model are absent: READY and the Graphiti episode are written by hand.
"Clean" scans every property of every node and relationship for the test's own quote and requires
no current View with the value.

Node cleanup is the ``store`` fixture's: Neo4j is wiped after each test, FalkorDB is a tmp file.
"""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.candidate_write import TURN_ID_NAMESPACE
from menhir.domain.session import new_session
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.mcp.tools.ingest.delete_memory import describe_erase
from menhir.services.candidate_approval import approve_structured_candidate
from menhir.services.candidate_service import CandidateService
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.ingest_intake import IngestIntakeMixin
from tests.infrastructure.test_candidate_mention_service_parity import (
    _Lifecycle,
    _seed_entity,
    store,  # noqa: F401 - fixture
    tag,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.online

_VALUE = 6


class _Intake(IngestIntakeMixin):
    """The real intake write (session id, source, ingest key, copy fence) with no worker queue."""

    def __init__(self, adapter: MemoryGraphAdapter) -> None:
        self.graph_adapter = adapter
        self._enrichment_enabled = False

    def enrichment_enabled(self) -> bool:
        return True


class _Crash(BaseException):
    """Stops an approval just before its write, as a dead process would."""


class _World:
    def __init__(self, graph: Any, label: str, tmp_path: Path) -> None:
        self.store, self.tag = graph, label
        token = uuidlib.uuid4().hex
        self.word = "".join(chr(ord("g") + int(c, 16)) for c in token[:12])
        self.ns = f"erase-{self.word}"
        self.quote = f"Apollo Service seats {_VALUE} in the {self.word} hall"
        self.adapter = MemoryGraphAdapter(graph)
        db = tmp_path / "erasure.sqlite"
        self.coordinator = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=GraphOperationsJournal(db_path=db),
            subjects=ErasureSubjectStore(db_path=db),
        )
        self.intake = _Intake(self.adapter)
        self.service = CandidateService(
            graph_adapter=self.adapter,
            lifecycle_service=_Lifecycle(),  # type: ignore[arg-type]
            ingest_service=self.intake,
            erasure_coordinator=self.coordinator,
        )

    # ---- writes

    def subject(self, name: str = "Apollo Service") -> str:
        return _seed_entity(self.store, self.tag, namespace=self.ns, name=name)

    def add(
        self, *, entity_uuid: str | None = None, namespace: str | None = None,
        quote: str | None = None, cluster: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = (
            {"entity_uuid": entity_uuid}
            if entity_uuid
            else {"mention": "Apollo Service", "kind": "Service"}
        )
        payload["rows"] = [{
            "attribute": "seats", "value_kind": "count", "value": _VALUE,
            "at": "2023-05-20T00:00:00+00:00", "quote": quote or self.quote,
        }]
        return self.adapter.create_candidate(
            content="a suggested seat count", source="painscan-friction",
            cluster_id=cluster or f"cluster-{self.word}", label="seat count",
            namespace=namespace or self.ns, structured=parse_structured_candidate(payload),
        )

    def approve(self, cand: str) -> dict[str, Any]:
        return asyncio.run(self.service.approve(cand, namespace=self.ns, evidence_tier="user"))

    def reject(self, cand: str) -> dict[str, Any]:
        return asyncio.run(self.service.reject(cand, namespace=self.ns))

    def resume(self, cand: str, state: dict[str, Any]) -> dict[str, Any]:
        """Run the approval from an already-read (possibly stale) state, under its old token."""
        return asyncio.run(approve_structured_candidate(
            self.adapter, cand, state, namespace=self.ns, evidence_tier="user",
            ingest_service=self.intake,
        ))

    def ingesting(self) -> tuple[str, str]:
        """A mention candidate whose evidence episode is queued."""
        cand = self.add()["uuid"]
        first = self.approve(cand)
        assert first.get("phase") == "ingesting", first
        episode = self.state(cand)["approval_episode_uuid"]
        assert episode
        return cand, episode

    def ready(self, episode: str, mentioned: str) -> str:
        """Enrichment's result: queue node READY, a Graphiti episode with the same words."""
        twin = str(uuidlib.uuid4())
        self.store.execute(
            "MATCH (e:Episodic {uuid:$e}) "
            "SET e.processing_state='READY', e.resolved_episode_uuid=$twin "
            "CREATE (:Episodic {uuid:$twin, name:'twin', content:e.content, namespace:e.namespace, "
            "group_id:e.namespace, created_at:e.created_at, valid_at:e.created_at})",
            params={"e": episode, "twin": twin},
        )
        self.store.execute(
            "MATCH (g:Episodic {uuid:$twin}), (n:Entity {uuid:$n}) "
            "CREATE (g)-[:MENTIONS {surfaces:[]}]->(n)",
            params={"twin": twin, "n": mentioned},
        )
        return twin

    def park_failed(self, episode: str) -> None:
        self.store.execute(
            "MATCH (e:Episodic {uuid:$e}) SET e.processing_state='FAILED', "
            "e.processing_completed_at='t1', e.retry_parked_for='t1', e.retry_parked_reason='terminal'",
            params={"e": episode},
        )

    def approved_mention(self) -> dict[str, str]:
        subject = self.subject()
        cand, episode = self.ingesting()
        twin = self.ready(episode, subject)
        done = self.approve(cand)
        assert done["status"] == "approved", done
        return {"cand": cand, "queue": episode, "graphiti": twin,
                "turn": turn_id(cand), "subject": subject}

    def approved_entity(self) -> dict[str, str]:
        subject = self.subject()
        cand = self.add(entity_uuid=subject)["uuid"]
        done = self.approve(cand)
        assert done["status"] == "approved", done
        return {"cand": cand, "turn": turn_id(cand), "subject": subject}

    def unlinked_episode(self, cand: str, monkeypatch: pytest.MonkeyPatch) -> str:
        """Approve, and die between committing the evidence episode and listing it."""
        listed = self.state(cand).get("approval_episode_uuids") or []

        def crash(**_: Any) -> None:
            raise _Crash

        with monkeypatch.context() as patch:
            patch.setattr(self.adapter, "set_candidate_episode", crash)
            with pytest.raises(_Crash):
                self.approve(cand)
        rows = self.store.execute(
            "MATCH (e:Episodic {session_id:$s, source:'candidate-approval'}) "
            "WHERE NOT e.uuid IN $listed RETURN e.uuid AS uuid",
            params={"s": f"candidate:{cand}", "listed": listed},
        )
        assert len(rows) == 1
        episode = rows[0]["uuid"]
        assert episode not in (self.state(cand).get("approval_episode_uuids") or [])
        self.assert_held(cand, "candidate_structured")
        self.assert_held(episode, "content")
        return episode

    def memory(self, content: str, *, session_id: str, source: str) -> str:
        """A memory stored through the real intake, as a client's ``add_memory`` is."""
        result = asyncio.run(self.intake.queue_episode_for_enrichment(
            content, new_session("client", session_id=session_id), source,
            namespace=self.ns,
        ))
        assert result.episode_id, result
        return str(result.episode_id)

    def pause_before_write(self, cand: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """Leave the candidate ``binding`` with nothing written."""

        def crash(**_: Any) -> None:
            raise _Crash

        with monkeypatch.context() as patch:
            patch.setattr(self.adapter, "write_approved_candidate", crash)
            with pytest.raises(_Crash):
                self.approve(cand)
        assert self.state(cand)["approval_state"] == "binding"

    def erase(self, uuid: str, **kwargs: Any) -> dict[str, Any]:
        return self.coordinator.erase_memory(uuid, **kwargs)

    # ---- reads

    def state(self, cand: str) -> dict[str, Any]:
        state = self.adapter.read_candidate_approval(uuid=cand, namespace=self.ns)
        assert state is not None
        return state

    def exists(self, uuid: str) -> bool:
        rows = self.store.execute(
            "MATCH (n) WHERE n.uuid = $u OR n.turn_id = $u RETURN count(n) AS c",
            params={"u": uuid},
        )
        return bool(rows[0]["c"])

    def holds(self, uuid: str) -> bool:
        rows = self.store.execute(
            "MATCH (n) WHERE n.uuid = $u OR n.turn_id = $u RETURN properties(n) AS p",
            params={"u": uuid},
        )
        return any(self.word + " hall" in str(dict(r["p"])) for r in rows)

    def holders(self) -> list[str]:
        """Every node or relationship with the quote's unique word in any property."""
        found: list[str] = []
        for row in self.store.execute("MATCH (n) RETURN labels(n) AS l, properties(n) AS p"):
            for key, value in dict(row["p"]).items():
                if self.word + " hall" in str(value):
                    found.append(f"{'/'.join(row['l'])}.{key}")
        for row in self.store.execute("MATCH ()-[r]->() RETURN type(r) AS t, properties(r) AS p"):
            for key, value in dict(row["p"]).items():
                if self.word + " hall" in str(value):
                    found.append(f"[{row['t']}].{key}")
        return sorted(found)

    def assert_held(self, uuid: str, prop: str) -> None:
        rows = self.store.execute(
            "MATCH (n) WHERE n.uuid = $u OR n.turn_id = $u RETURN properties(n) AS p",
            params={"u": uuid},
        )
        assert any(self.quote in str(r["p"].get(prop)) for r in rows), (uuid, prop, rows)

    def assert_assertion_held(self, turn: str) -> None:
        rows = self.store.execute(
            "MATCH (:TurnEvidence {turn_id:$t})-[:FOUNDS]->(a:TypedAssertion) "
            "RETURN a.stated_span AS span",
            params={"t": turn},
        )
        assert [r["span"] for r in rows] == [self.quote], rows

    def current_values(self, subject: str) -> list[str]:
        rows = self.store.execute(
            "MATCH (v:Entity {view_kind:'scalar_state', view_subject_uuid:$s}) "
            "WHERE coalesce(v.view_current, true) RETURN v.ss_value AS value",
            params={"s": subject},
        )
        return [str(r["value"]) for r in rows]

    def assert_approved_copies(self, ids: dict[str, str]) -> None:
        """The setup really holds the quote everywhere the case says, and shows the value."""
        self.assert_held(ids["cand"], "candidate_structured")
        for episode in ("queue", "graphiti"):
            if episode in ids:
                self.assert_held(ids[episode], "content")
        self.assert_held(ids["turn"], "text")
        self.assert_assertion_held(ids["turn"])
        assert self.current_values(ids["subject"]) == [str(_VALUE)]

    def assert_clean(self, subject: str | None = None) -> None:
        values = self.current_values(subject) if subject else []
        left = self.holders()
        assert (left, values) == ([], []), f"quote left in {left}; current View values {values}"


def turn_id(cand: str) -> str:
    return str(uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:" + cand))


@pytest.fixture
def world(store: Any, tag: str, tmp_path: Path) -> _World:  # noqa: F811
    return _World(store, tag, tmp_path)


# --------------------------------------------------------------------------- approved


@pytest.mark.parametrize("copy", ["queue", "graphiti", "turn", "cand"])
def test_mention_form_erase_from_any_copy(world: _World, copy: str) -> None:
    ids = world.approved_mention()
    world.assert_approved_copies(ids)

    out = world.erase(ids[copy])

    assert out["reason"] == "erased", out
    world.assert_clean(ids["subject"])


def test_entity_form_erase_by_the_turn(world: _World) -> None:
    ids = world.approved_entity()
    world.assert_approved_copies(ids)

    out = world.erase(ids["turn"])

    assert out["reason"] == "erased", out
    world.assert_clean(ids["subject"])


def test_entity_form_erase_by_the_subject_then_the_message_it_names(world: _World) -> None:
    """Erasing an entity keeps its claims' source messages and names them (docs/your-data.md).

    The suggestion is one more copy of that message, so it goes when the message does.
    """
    ids = world.approved_entity()
    world.assert_approved_copies(ids)

    first = world.erase(ids["subject"])

    assert first["reason"] == "erased", first
    named = first["derived"]["reread_blocked_sources"]
    assert named == [ids["turn"]], first
    reply = describe_erase(ids["subject"], first)
    assert "The message text is still stored" in reply and ids["turn"] in reply, reply
    assert world.holders() == ["Entity.candidate_structured", "TurnEvidence.text"]

    second = world.erase(named[0])

    assert second["reason"] == "erased", second
    world.assert_clean(ids["subject"])


def test_erasing_the_older_of_two_approval_episodes(world: _World) -> None:
    subject = world.subject()
    cand, old = world.ingesting()
    world.park_failed(old)
    assert world.approve(cand)["reason"] == "episode_failed"
    assert world.approve(cand)["phase"] == "ingesting"
    new = world.state(cand)["approval_episode_uuid"]
    world.ready(new, subject)
    assert world.approve(cand)["status"] == "approved"
    assert world.state(cand)["approval_episode_uuids"] == [old, new]
    world.assert_approved_copies(
        {"cand": cand, "queue": new, "turn": turn_id(cand), "subject": subject}
    )
    world.assert_held(old, "content")

    out = world.erase(old)

    assert out["reason"] == "erased", out
    world.assert_clean(subject)


# --------------------------------------------------------------------------- not finished yet


def test_episode_committed_but_not_linked(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    cand = world.add()["uuid"]
    episode = world.unlinked_episode(cand, monkeypatch)

    out = world.erase(episode)

    assert out["reason"] == "erased", out
    world.assert_clean()


@pytest.mark.parametrize("target", ["cand", "first", "second"])
def test_second_attempts_episode_committed_but_not_linked(
    world: _World, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """The first attempt's episode is listed, the second's is not: any id reaches both."""
    cand, first = world.ingesting()
    world.park_failed(first)
    assert world.approve(cand)["reason"] == "episode_failed"
    second = world.unlinked_episode(cand, monkeypatch)
    world.assert_held(first, "content")

    out = world.erase({"cand": cand, "first": first, "second": second}[target])

    assert out["reason"] == "erased", out
    world.assert_clean()


def test_erasing_a_memory_admitted_on_the_approval_turn(world: _World) -> None:
    ids = world.approved_entity()
    memory = world.memory("an unrelated remark", session_id="chat-1", source="cli")
    world.store.execute(
        "MATCH (e:Episodic {uuid:$e}), (t:TurnEvidence {turn_id:$t}) CREATE (e)-[:ADMITTED_ON]->(t)",
        params={"e": memory, "t": ids["turn"]},
    )
    world.assert_approved_copies(ids)

    out = world.erase(memory)

    assert out["reason"] == "erased", out
    world.assert_clean(ids["subject"])


def test_erasing_one_claim_keeps_its_message_and_names_it(world: _World) -> None:
    """A typed-assertion id erases that claim only (docs/your-data.md); the message clears the rest."""
    ids = world.approved_entity()
    world.assert_approved_copies(ids)
    rows = world.store.execute(
        "MATCH (:TurnEvidence {turn_id:$t})-[:FOUNDS]->(a:TypedAssertion) RETURN a.assertion_id AS id",
        params={"t": ids["turn"]},
    )
    claim = rows[0]["id"]

    first = world.erase(claim)

    assert first["reason"] == "erased", first
    assert ids["turn"] in describe_erase(claim, first)
    assert world.holds(ids["turn"]) and world.holds(ids["cand"])

    second = world.erase(ids["turn"])

    assert second["reason"] == "erased", second
    world.assert_clean(ids["subject"])


def test_a_memory_posing_as_approval_evidence_cannot_erase_a_suggestion(world: _World) -> None:
    """``source`` and ``session_id`` are the client's to choose, so they prove nothing."""
    cand = world.add()["uuid"]
    forged = world.memory(
        "something else entirely", session_id=f"candidate:{cand}", source="candidate-approval"
    )
    rows = world.store.execute(
        "MATCH (e:Episodic {uuid:$e}) RETURN e.source AS source, e.session_id AS session",
        params={"e": forged},
    )
    assert [(r["source"], r["session"]) for r in rows] == [
        ("candidate-approval", f"candidate:{cand}")
    ], "the forgery did not reach the graph, so this case proves nothing"

    out = world.erase(forged)

    assert out["reason"] == "erased", out
    world.assert_held(cand, "candidate_structured")
    assert world.state(cand)["approval_state"] == "pending"


@pytest.mark.parametrize("phase", ["ingesting", "binding"])
def test_erase_mid_approval_then_the_old_token_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    subject = world.subject()
    cand, episode = world.ingesting()
    world.ready(episode, subject)
    world.store.execute(  # another memory names the subject, so the erase leaves it in place
        "MATCH (n:Entity {uuid:$n}) CREATE (:Episodic {uuid:$e, namespace:n.namespace, "
        "group_id:n.namespace, content:'unrelated'})-[:MENTIONS {surfaces:[]}]->(n)",
        params={"n": subject, "e": str(uuidlib.uuid4())},
    )
    if phase == "binding":
        world.pause_before_write(cand, monkeypatch)
    stale = world.state(cand)
    assert stale["approval_state"] == phase and stale["approval_token"]
    world.assert_held(cand, "candidate_structured")
    world.assert_held(episode, "content")

    out = world.erase(episode)
    assert out["reason"] == "erased", out
    # Re-derivation has finished: a subject still flagged would stop the write before the fence.
    world.store.execute(
        "MATCH (n:Entity {uuid:$n}) REMOVE n.rederive_pending", params={"n": subject}
    )

    real: Callable[..., dict[str, Any]] = world.adapter.write_approved_candidate
    writes: list[tuple[str, str]] = []

    def recorded(**kwargs: Any) -> dict[str, Any]:
        result = real(**kwargs)
        writes.append((kwargs["approval_token"], result["status"]))
        return result

    monkeypatch.setattr(world.adapter, "write_approved_candidate", recorded)
    late = [world.resume(cand, stale)]
    if phase == "ingesting":  # also a worker that had not yet enqueued: it copies the quote again
        late.append(world.resume(cand, {**stale, "approval_episode_uuid": None}))

    assert all(r["status"] != "approved" for r in late), late
    if phase == "binding":  # the stale write itself was attempted, under the old token
        assert [t for t, _ in writes] == [stale["approval_token"]], writes
        assert writes[0][1] != "written", writes
    assert not world.exists(turn_id(cand))
    world.assert_clean(subject)


def test_turn_committed_after_the_lookup_and_before_the_seal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = world.subject()
    cand, episode = world.ingesting()
    twin = world.ready(episode, subject)
    world.pause_before_write(cand, monkeypatch)
    stale = world.state(cand)
    assert not world.exists(turn_id(cand))
    world.assert_held(cand, "candidate_structured")
    world.assert_held(episode, "content")
    lookup = world.adapter.erasure_evidence_uuids
    committed: list[dict[str, Any]] = []

    def lookup_then_commit(node_uuid: str, **kwargs: Any) -> list[str]:
        found = lookup(node_uuid, **kwargs)
        if node_uuid == twin and not committed:  # the last lookup of this erase
            committed.append(world.resume(cand, stale))
            world.assert_approved_copies(
                {"cand": cand, "turn": turn_id(cand), "subject": subject}
            )
        return found

    monkeypatch.setattr(world.adapter, "erasure_evidence_uuids", lookup_then_commit)

    out = world.erase(episode)

    assert [r["status"] for r in committed] == ["approved"], committed
    assert out["reason"] == "erased", out
    world.assert_clean(subject)


def _after_first_lookup(
    world: _World, monkeypatch: pytest.MonkeyPatch, commit: Callable[[], Any]
) -> None:
    """Run ``commit`` once, right after the erase has listed what it covers."""
    lookup = world.adapter.erasure_evidence_uuids
    done: list[bool] = []

    def lookup_then_commit(node_uuid: str, **kwargs: Any) -> list[str]:
        found = lookup(node_uuid, **kwargs)
        if not done:
            done.append(True)
            commit()
        return found

    monkeypatch.setattr(world.adapter, "erasure_evidence_uuids", lookup_then_commit)


def test_message_committed_after_the_lookup_and_before_the_seal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2035: the seal finds the message an approval saved since the lookup, and its twin."""
    subject = world.subject()
    cand = world.add()["uuid"]
    saved: list[str] = []

    def commit() -> None:
        message = world.unlinked_episode(cand, monkeypatch)
        saved.extend([message, world.ready(message, subject)])

    _after_first_lookup(world, monkeypatch, commit)

    out = world.erase(cand)

    assert len(saved) == 2
    assert out["reason"] == "erased", out
    assert [world.exists(u) for u in saved] == [False, False]
    world.assert_clean(subject)


def test_erase_report_counts_a_message_committed_before_the_seal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report counts one more deleted node than the same erase with no message."""
    quiet = world.add(cluster=f"quiet-{world.word}", quote="Apollo Service seats 6 quietly")
    plain = world.erase(quiet["uuid"])
    cand = world.add()["uuid"]
    _after_first_lookup(world, monkeypatch, lambda: world.unlinked_episode(cand, monkeypatch))

    out = world.erase(cand)

    assert out["graph_deleted"] == plain["graph_deleted"] + 1, (plain, out)


def test_second_message_committed_before_the_seal_of_the_first(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erasing a failed attempt's message also covers the one a retry saves meanwhile."""
    cand, first = world.ingesting()
    world.park_failed(first)
    assert world.approve(cand)["reason"] == "episode_failed"
    lookup = world.adapter.erasure_evidence_uuids
    saved: list[str] = []

    def lookup_then_commit(node_uuid: str, **kwargs: Any) -> list[str]:
        found = lookup(node_uuid, **kwargs)
        if node_uuid == first and not saved:
            saved.append(world.unlinked_episode(cand, monkeypatch))
        return found

    monkeypatch.setattr(world.adapter, "erasure_evidence_uuids", lookup_then_commit)

    out = world.erase(first)

    assert out["reason"] == "erased", out
    assert [world.holds(u) for u in saved] == [False]  # an empty tombstone stays
    world.assert_clean()


def test_turn_of_an_erased_suggestion_committed_before_the_seal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erasing a suggestion while its approval commits: the approval's turn goes with it."""
    subject = world.subject()
    cand = world.add(entity_uuid=subject)["uuid"]

    def commit() -> None:
        assert world.approve(cand)["status"] == "approved"
        world.assert_approved_copies({"cand": cand, "turn": turn_id(cand), "subject": subject})

    _after_first_lookup(world, monkeypatch, commit)

    out = world.erase(cand)

    assert out["reason"] == "erased", out
    assert not world.exists(turn_id(cand))
    world.assert_clean(subject)


# --------------------------------------------------------------------------- existing guarantees


def test_candidate_in_another_namespace_is_untouched(world: _World) -> None:
    _, episode = world.ingesting()
    other = f"{world.ns}-other"
    foreign = world.add(namespace=other, quote="Apollo Service seats 6 elsewhere")["uuid"]
    world.store.execute(
        "MATCH (c:Entity {uuid:$c}) SET c.approval_episode_uuids=[$e], c.approval_episode_uuid=$e",
        params={"c": foreign, "e": episode},
    )
    read = "MATCH (c:Entity {uuid:$c}) RETURN properties(c) AS p"
    before = world.store.execute(read, params={"c": foreign})
    assert before[0]["p"]["approval_episode_uuids"] == [episode]
    world.assert_held(episode, "content")

    out = world.erase(episode)

    assert out["reason"] == "erased", out
    assert not world.holds(episode)
    assert world.store.execute(read, params={"c": foreign}) == before


def _late_twin_during_erase(
    world: _World, episode: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[str]]:
    """Link a Graphiti episode after the erase has sealed its targets, just before the delete.

    (A twin linked earlier is picked up by the seal, so it never reaches the follow-up.)
    Returns the twin uuid and the twin lookups made for the queue node, one per erase.
    """
    twin = str(uuidlib.uuid4())
    lookup: Callable[..., list[str]] = world.adapter.episodic_twin_uuids
    delete: Callable[..., Any] = world.adapter.delete_memory_detailed
    calls: list[str] = []
    linked: list[str] = []

    def counted_lookup(node_uuid: str, **kwargs: Any) -> list[str]:
        if node_uuid == episode:
            calls.append(node_uuid)
        return lookup(node_uuid, **kwargs)

    def link_then_delete(target: str, **kwargs: Any) -> Any:
        if target == episode and not linked:
            linked.append(twin)
            world.store.execute(
                "MATCH (e:Episodic {uuid:$e}) SET e.resolved_episode_uuid=$twin "
                "CREATE (:Episodic {uuid:$twin, name:'twin', content:e.content, "
                "namespace:e.namespace, group_id:e.namespace, created_at:e.created_at, "
                "valid_at:e.created_at})",
                params={"e": episode, "twin": twin},
            )
            world.assert_held(twin, "content")
        return delete(target, **kwargs)

    monkeypatch.setattr(world.adapter, "episodic_twin_uuids", counted_lookup)
    monkeypatch.setattr(world.adapter, "delete_memory_detailed", link_then_delete)
    return twin, calls


def test_late_twin_on_the_other_attempts_episode_is_erased_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand, first = world.ingesting()
    world.park_failed(first)
    assert world.approve(cand)["reason"] == "episode_failed"
    second = world.unlinked_episode(cand, monkeypatch)
    twin, _ = _late_twin_during_erase(world, second, monkeypatch)

    out = world.erase(first)

    assert out["reason"] == "erased", out
    assert out.get("late_twin_erased") == "erased", out
    assert not world.exists(twin)
    world.assert_clean()


@pytest.mark.parametrize("late_twin", [False, True], ids=["plain", "late-twin"])
def test_reject_then_add_the_same_cluster_again(
    world: _World, monkeypatch: pytest.MonkeyPatch, late_twin: bool
) -> None:
    cand, episode = world.ingesting()
    world.park_failed(episode)
    assert world.approve(cand)["reason"] == "episode_failed"
    world.assert_held(cand, "candidate_structured")
    world.assert_held(episode, "content")
    twin, calls = (
        _late_twin_during_erase(world, episode, monkeypatch) if late_twin else ("", [])
    )

    rejected = world.reject(cand)

    assert rejected["status"] == "rejected", rejected
    if late_twin:
        assert len(calls) >= 2, "the late twin follow-up did not run"
        assert not world.exists(twin)
    assert not world.exists(cand)
    world.assert_clean()

    again = world.add()

    assert again["created"] is True and again["uuid"] != cand, again
    assert world.state(again["uuid"])["approval_state"] == "pending"


def test_erasing_an_unapproved_candidates_episode_reports_no_turn(world: _World) -> None:
    cand, episode = world.ingesting()
    turn = turn_id(cand)
    assert not world.exists(turn)
    world.assert_held(episode, "content")

    preview = world.erase(episode, dry_run=True)
    out = world.erase(episode)

    # An unresolved queue node may stay as an empty tombstone, so count what lost the words.
    gone = [u for u in (episode, cand) if not world.holds(u)]
    assert out["reason"] == "erased" and not out.get("incomplete_reasons"), out
    assert out["graph_deleted"] == len(gone), (out, gone)
    assert preview["subjects"] == len(gone), (preview, gone)
    assert turn not in f"{preview} {out} {describe_erase(episode, out)}"
