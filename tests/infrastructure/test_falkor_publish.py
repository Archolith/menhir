"""Offline contract of the one-command Falkor publish adapter (#1483): capture, limits, outcomes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.falkordb.operations.graph_ops import FalkorGraphMaintenanceOperations
from graphiti_core.edges import EntityEdge, EpisodicEdge, save_entity_edge_rows
from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk_tx

from menhir.infrastructure import falkor_publish as fp
from menhir.infrastructure.falkor_atomic import (
    POSTCONDITION_ABORT_TEXT,
    RETRYABLE_ABORT_TEXT,
    FalkorAtomicWriteUnsupported,
)
from menhir.infrastructure.fence_reasons import fence_reason_class
from menhir.infrastructure.publish_fence import PublishFenced
from menhir.services.enrichment_failures import classify_enrichment_failure, persisted_failure_text


class Vetoed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ResponseError(Exception):
    """Named like redis's: the adapter tells server errors apart by type name."""


def _capture() -> fp.PublishCapture:
    capture = fp.PublishCapture(object(), dict)
    capture.plan.guard("RETURN null AS veto")
    capture.fenced = True
    return capture


def _dispatch(send: Any, settle: Any = None) -> fp.PublishDispatch:
    def unused(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise AssertionError("no settle expected")

    return fp.PublishDispatch(
        q_uuid="q-1", episode_uuid="twin-1", dispatch_id="d-1", send=send,
        settle=settle or unused, veto=Vetoed,
    )


def _reply(veto: str | None = None) -> Any:
    async def send(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        return [{"veto": veto, "mx_s0": 0 if veto else 1, "mx_ok": 1}]

    return send


async def test_capture_records_writes_and_folds_graphiti_entity_saves() -> None:
    capture = fp.PublishCapture(object(), dict)
    save = "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n:LABEL SET n = node RETURN n.uuid AS uuid"
    result = await capture.run([
        (save.replace("LABEL", "Entity:Person"), {"nodes": [{"uuid": "a"}]}),
        (save.replace("LABEL", "Entity"), {"nodes": [{"uuid": "b"}]}),
        (save.replace("LABEL", "Entity:Person"), {"nodes": [{"uuid": "c"}]}),
    ])
    assert [step.params for step in capture.plan.steps] == [
        {"nodes": [{"uuid": "a"}, {"uuid": "c"}]}, {"nodes": [{"uuid": "b"}]},
    ]
    assert result is None  # nothing has run yet, so there are no rows to read
    with pytest.raises(FalkorAtomicWriteUnsupported):
        await capture.run("MATCH (n) RETURN n.uuid AS uuid")  # a read cannot be answered


async def test_entity_saves_with_a_repeated_uuid_keep_their_order() -> None:
    capture = fp.PublishCapture(object(), dict)
    save = "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n:LABEL SET n = node"
    statements = [
        (save.replace("LABEL", "Entity:Person"), {"nodes": [{"uuid": "a"}]}),
        (save.replace("LABEL", "Entity"), {"nodes": [{"uuid": "b"}]}),
        (save.replace("LABEL", "Entity:Person"), {"nodes": [{"uuid": "a"}]}),
    ]
    await capture.run(statements)
    assert [step.params for step in capture.plan.steps] == [params for _q, params in statements]


async def test_a_veto_raises_its_reason_and_a_commit_runs_the_callbacks() -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    with pytest.raises(Vetoed, match="epoch_moved"):
        await fp.dispatch_publish(capture, _dispatch(_reply("epoch_moved")))

    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    seen: list[Any] = []
    capture.on_commit(seen.append)
    outcome = await fp.dispatch_publish(capture, _dispatch(_reply()))
    assert outcome is not None and outcome.counts["a"] == 1
    assert seen == [outcome]


async def test_a_failed_postcondition_becomes_its_failure_reason() -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="commit", at_least=1, failure="link_target_missing")

    async def aborts(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise ResponseError(f"ArgumentError: {POSTCONDITION_ABORT_TEXT}")

    with pytest.raises(Vetoed, match="link_target_missing"):
        await fp.dispatch_publish(capture, _dispatch(aborts))


async def test_other_server_errors_are_raised_unsettled() -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")

    async def refused(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise ResponseError("Division by zero")

    with pytest.raises(ResponseError, match="Division by zero"):
        await fp.dispatch_publish(capture, _dispatch(refused))


def _settled(linked: bool | None) -> Any:
    calls: list[dict[str, object]] = []

    def settle(query: str, params: dict[str, object]) -> list[dict[str, object]]:
        assert query == fp.SETTLE_CYPHER
        calls.append(params)
        if linked is None:
            raise OSError("graph unavailable")
        return [{"linked": linked}]

    settle.calls = calls  # type: ignore[attr-defined]
    return settle


async def _broken(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
    raise ConnectionError("connection reset")


async def test_an_interrupted_dispatch_is_settled() -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    seen: list[Any] = []
    capture.on_commit(seen.append)
    settle = _settled(True)
    assert await fp.dispatch_publish(capture, _dispatch(_broken, settle)) is None
    assert seen == [None]  # committed, but its result columns were never read
    assert settle.calls == [{"q_uuid": "q-1", "episode_uuid": "twin-1", "dispatch_id": "d-1"}]

    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    with pytest.raises(ConnectionError):
        await fp.dispatch_publish(capture, _dispatch(_broken, _settled(False)))

    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    with pytest.raises(fp.FalkorPublishOutcomeUnknown) as unknown:
        await fp.dispatch_publish(capture, _dispatch(_broken, _settled(None)))
    assert isinstance(unknown.value.__cause__, ConnectionError)
    assert classify_enrichment_failure(unknown.value) == "manual_review"
    assert classify_enrichment_failure(persisted_failure_text(unknown.value)) == "manual_review"


@pytest.mark.parametrize("linked", [True, False, None])
async def test_a_cancellation_is_settled_and_always_re_raised(linked: bool | None) -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    settle = _settled(linked)

    async def cancelled(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await fp.dispatch_publish(capture, _dispatch(cancelled, settle))
    assert len(settle.calls) == 1


async def test_a_publish_without_its_guard_or_over_a_limit_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise AssertionError("nothing may be sent")

    capture = fp.PublishCapture(object(), dict)
    capture.plan.write("CREATE (:A)", label="a")
    with pytest.raises(fp.FalkorPublishNotComposed):
        await fp.dispatch_publish(capture, _dispatch(never))

    monkeypatch.setattr(fp, "MAX_PUBLISH_ENTITY_EDGES", 2)
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    capture.note_size(entity_nodes=1, entity_edges=3)
    with pytest.raises(fp.FalkorPublishTooLarge) as refused:
        await fp.dispatch_publish(capture, _dispatch(never))
    assert classify_enrichment_failure(refused.value) == "manual_review"
    assert classify_enrichment_failure(persisted_failure_text(refused.value)) == "manual_review"


async def test_settle_waits_no_longer_than_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()

    def hangs(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        release.wait(5)
        return [{"linked": True}]

    monkeypatch.setattr(fp, "SETTLE_TIMEOUT_S", 0.05)
    try:
        assert await fp.settle_outcome(_dispatch(_broken, hangs)) == fp.SETTLED_UNKNOWN
    finally:
        release.set()


async def test_an_outcome_is_settled_while_waiting_writers_fill_the_default_pool() -> None:
    """The publish holds the namespace fence lock; every pool worker can be waiting for it."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
    fence = threading.Lock()

    def waiting_writer() -> None:
        with fence:
            pass

    fence.acquire()
    writers = [asyncio.create_task(asyncio.to_thread(waiting_writer)) for _ in range(4)]
    await asyncio.sleep(0)
    try:
        settling = fp.settle_outcome(_dispatch(_broken, _settled(True)))
        assert await asyncio.wait_for(settling, timeout=5) == fp.SETTLED_COMMITTED
    finally:
        fence.release()
        await asyncio.gather(*writers)


async def test_repeated_uuids_fold_in_waves_and_stay_under_the_step_limit() -> None:
    capture = fp.PublishCapture(object(), dict)
    save = "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n:LABEL SET n = node"
    statements = [(save.replace("LABEL", "Entity"), {"nodes": [{"uuid": f"n{i}"}]}) for i in range(100)]
    statements.append((save.replace("LABEL", "Entity:Person"), {"nodes": [{"uuid": "n0"}]}))
    await capture.run(statements)
    # The repeated n0 goes into a second wave, after the first wave's save of n0.
    assert [len(step.params["nodes"]) for step in capture.plan.steps] == [100, 1]
    assert "Person" in capture.plan.steps[1].query


async def test_too_many_statements_is_a_publish_size_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = fp.PublishCapture(object(), dict, plan=fp.FalkorCommandPlan(fp.CommandLimits(max_steps=1)))
    await capture.run("CREATE (:A)")
    with pytest.raises(fp.FalkorPublishTooLarge):
        await capture.run("CREATE (:B)")


async def test_a_cancel_settled_as_committed_still_runs_the_callbacks() -> None:
    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    seen: list[Any] = []
    capture.on_commit(seen.append)

    async def cancelled(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await fp.dispatch_publish(capture, _dispatch(cancelled, _settled(True)))
    assert seen == [None]


async def test_a_cancel_during_the_settle_wait_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    recorded: list[dict[str, object]] = []

    def record(**kwargs: object) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr("menhir.infrastructure.telemetry.record_lifecycle_event", record)

    def blocks(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        started.set()
        release.wait(5)
        return [{"linked": True}]

    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    seen: list[Any] = []
    capture.on_commit(seen.append)
    task = asyncio.create_task(fp.dispatch_publish(capture, _dispatch(_broken, blocks)))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert [event["state"] for event in recorded] == [fp.SETTLED_UNKNOWN]
    assert seen == []


async def test_a_second_cancel_during_the_settle_wait_stays_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    recorded: list[dict[str, object]] = []

    def record(**kwargs: object) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr("menhir.infrastructure.telemetry.record_lifecycle_event", record)

    async def cancelled(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise asyncio.CancelledError

    def blocks(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        started.set()
        release.wait(5)
        return [{"linked": True}]

    capture = _capture()
    capture.plan.write("CREATE (:A)", label="a")
    seen: list[Any] = []
    capture.on_commit(seen.append)
    task = asyncio.create_task(fp.dispatch_publish(capture, _dispatch(cancelled, blocks)))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert task.cancelled()
    assert [event["state"] for event in recorded] == [fp.SETTLED_UNKNOWN]
    assert seen == []


async def test_link_steps_check_their_rows_and_split_entity_facts() -> None:
    capture = fp.PublishCapture(object(), dict)
    mentions = [
        {"uuid": "m1", "source_node_uuid": "ep-1", "target_node_uuid": "a"},
        {"uuid": "m2", "source_node_uuid": "ep-1", "target_node_uuid": "b"},
    ]
    await capture.run(
        "UNWIND $episodic_edges AS edge MATCH (episode:Episodic) "
        "MATCH (node:Entity {uuid: edge.target_node_uuid}) "
        "MERGE (episode)-[e:MENTIONS {uuid: edge.uuid}]->(node)",
        episodic_edges=mentions,
    )
    mention_steps = [step for step in capture.plan.steps if set(step.params) == {"episodic_edges"}]
    assert len(mention_steps) == 1
    assert mention_steps[0].params["episodic_edges"] == mentions
    assert mention_steps[0].at_least == 2
    assert mention_steps[0].failure == "links_not_written"
    assert mention_steps[0].retryable is True

    await capture.run(
        "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n = node",
        nodes=[{"uuid": "a"}, {"uuid": "b"}],
    )
    rows = [
        {"uuid": "f1", "source_node_uuid": "a", "target_node_uuid": "b"},
        {"uuid": "f2", "source_node_uuid": "a", "target_node_uuid": "gone"},
        {"uuid": "f3", "source_node_uuid": "b", "target_node_uuid": "a"},
        {"uuid": "f4", "source_node_uuid": "gone", "target_node_uuid": "b"},
        {"uuid": "f5", "source_node_uuid": "a", "target_node_uuid": "merged"},
    ]
    await capture.run(
        "UNWIND $entity_edges AS edge MATCH (source:Entity) MATCH (target:Entity) "
        "MERGE (source)-[r:RELATES_TO {uuid: edge.uuid}]->(target)",
        entity_edges=rows,
    )
    fact_steps = [step for step in capture.plan.steps if set(step.params) == {"entity_edges"}]
    assert [step.params["entity_edges"] for step in fact_steps] == [
        [rows[0], rows[2]],
        [rows[1], rows[3], rows[4]],
    ]
    assert fact_steps[0].at_least == 2
    assert fact_steps[0].failure == "links_not_written"
    assert fact_steps[0].retryable is True
    assert fact_steps[1].at_least is None
    assert fact_steps[1].failure is None
    assert fact_steps[1].retryable is False


async def test_a_save_of_new_and_loaded_facts_keeps_its_checks_and_its_loaded_uuids() -> None:
    capture = fp.PublishCapture(object(), dict)
    await capture.run(
        "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n = node",
        nodes=[{"uuid": "a"}, {"uuid": "b"}],
    )
    rows = [
        {"uuid": "new", "source_node_uuid": "a", "target_node_uuid": "b"},
        {"uuid": "loaded", "source_node_uuid": "b", "target_node_uuid": "a"},
        {"uuid": "loaded-elsewhere", "source_node_uuid": "a", "target_node_uuid": "unsaved"},
    ]
    loaded = ["loaded", "loaded-elsewhere"]
    result = await capture.run(
        "UNWIND $entity_edges AS edge MERGE (a)-[r:RELATES_TO {uuid: edge.uuid}]->(b) "
        "SET r.loaded = edge.uuid IN $loaded_uuids",
        entity_edges=rows,
        loaded_uuids=loaded,
    )

    assert result is None  # the fork must not read "no rows yet" as "every loaded fact was deleted"
    checked, unchecked = [step for step in capture.plan.steps if "entity_edges" in step.params]
    assert checked.params == {"entity_edges": rows[:1], "loaded_uuids": loaded}
    assert (checked.at_least, checked.failure, checked.retryable) == (1, "links_not_written", True)
    # A loaded fact may have been deleted meanwhile: it is skipped, even between saved entities.
    assert unchecked.params == {"entity_edges": rows[1:], "loaded_uuids": loaded}
    assert (unchecked.at_least, unchecked.failure, unchecked.retryable) == (None, None, False)


@pytest.mark.parametrize("stored", [True, False], ids=["loaded", "new"])
async def test_only_a_batch_of_loaded_facts_may_write_fewer_links(stored: bool) -> None:
    """The fork saves an all-loaded batch with its own statement, without ``loaded_uuids``."""
    capture = fp.PublishCapture(object(), dict)
    ada, rome = (EntityNode(name=name, group_id="ns") for name in ("Ada", "Rome"))
    await capture.run(
        "UNWIND $nodes AS node MERGE (n:Entity {uuid: node.uuid}) SET n = node",
        nodes=[{"uuid": ada.uuid}, {"uuid": rome.uuid}],
    )
    fact = EntityEdge(
        group_id="ns", source_node_uuid=ada.uuid, target_node_uuid=rome.uuid,
        created_at=datetime(2026, 1, 1, tzinfo=UTC), name="LIVES_IN", fact="Ada lives in Rome",
    )
    fact._loaded_from_store = stored
    row = {"uuid": fact.uuid, "source_node_uuid": ada.uuid, "target_node_uuid": rome.uuid}
    await save_entity_edge_rows(capture.run, [fact], [row], GraphProvider.FALKORDB)

    [step] = [step for step in capture.plan.steps if "entity_edges" in step.params]
    assert step.params == {"entity_edges": [row]}
    assert step.at_least == (None if stored else 1)


async def test_empty_link_lists_keep_todays_unchecked_step() -> None:
    capture = fp.PublishCapture(object(), dict)
    await capture.run("UNWIND $episodic_edges AS edge MERGE (a)-[:MENTIONS]->(b)", episodic_edges=[])
    await capture.run("UNWIND $entity_edges AS edge MERGE (a)-[:RELATES_TO]->(b)", entity_edges=[])
    assert [step.params for step in capture.plan.steps] == [
        {"episodic_edges": []},
        {"entity_edges": []},
    ]
    for step in capture.plan.steps:
        assert step.at_least is None
        assert step.failure is None
        assert step.retryable is False


async def test_retryable_link_abort_vetoes_links_not_written() -> None:
    capture = _capture()
    capture.plan.write(
        "CREATE (:A)", label="links", at_least=1, failure="links_not_written", retryable=True
    )
    capture.plan.write("CREATE (:B)", label="commit", at_least=1, failure="link_target_missing")

    async def link_abort(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise ResponseError(RETRYABLE_ABORT_TEXT)

    with pytest.raises(Vetoed, match="links_not_written"):
        await fp.dispatch_publish(capture, _dispatch(link_abort))


async def test_range_abort_with_both_link_checks_vetoes_the_ordinary_failure() -> None:
    capture = _capture()
    capture.plan.write(
        "CREATE (:A)", label="links", at_least=1, failure="links_not_written", retryable=True
    )
    capture.plan.write("CREATE (:B)", label="commit", at_least=1, failure="link_target_missing")

    async def range_abort(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise ResponseError(f"ArgumentError: {POSTCONDITION_ABORT_TEXT}")

    with pytest.raises(Vetoed, match="link_target_missing"):
        await fp.dispatch_publish(capture, _dispatch(range_abort))


def test_links_not_written_is_unknown_and_retryable() -> None:
    assert fence_reason_class("links_not_written") == "unknown"
    assert classify_enrichment_failure(PublishFenced("links_not_written")) == "retryable"
    text = persisted_failure_text(PublishFenced("links_not_written"))
    assert classify_enrichment_failure(text) == "retryable"


async def test_graphiti_bulk_tx_installs_the_link_postconditions() -> None:
    capture = fp.PublishCapture(object(), dict)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    episode = EpisodicNode(
        uuid="ep-1", name="episode", group_id="g", source=EpisodeType.text,
        source_description="test", content="hello", valid_at=now, created_at=now,
    )
    entity_a = EntityNode(
        uuid="n-a", name="Ada", group_id="g", name_embedding=[1.0, 0.0], created_at=now,
    )
    entity_b = EntityNode(
        uuid="n-b", name="Bob", group_id="g", name_embedding=[1.0, 0.0], created_at=now,
    )
    episodic_edge = EpisodicEdge(
        uuid="e-ep", group_id="g", source_node_uuid=episode.uuid,
        target_node_uuid=entity_a.uuid, created_at=now,
    )
    entity_edge = EntityEdge(
        uuid="e-1", group_id="g", source_node_uuid=entity_a.uuid,
        target_node_uuid=entity_b.uuid, created_at=now, name="KNOWS", fact="Ada knows Bob",
        fact_embedding=[1.0, 0.0], valid_at=now,
    )
    driver = SimpleNamespace(
        provider=GraphProvider.FALKORDB, graph_ops=FalkorGraphMaintenanceOperations(),
    )
    await add_nodes_and_edges_bulk_tx(
        capture,
        episodic_nodes=[episode],
        episodic_edges=[episodic_edge],
        entity_nodes=[entity_a, entity_b],
        entity_edges=[entity_edge],
        embedder=object(),
        driver=driver,
    )
    mentions = [step for step in capture.plan.steps if set(step.params) == {"episodic_edges"}]
    facts = [step for step in capture.plan.steps if set(step.params) == {"entity_edges"}]
    assert len(mentions) == 1
    assert len(facts) == 1
    for step in (mentions[0], facts[0]):
        assert step.at_least == 1
        assert step.failure == "links_not_written"
        assert step.retryable is True
