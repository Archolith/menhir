"""Offline contract of the one-command Falkor publish adapter (#1483): capture, limits, outcomes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from menhir.infrastructure import falkor_publish as fp
from menhir.infrastructure.falkor_atomic import FalkorAtomicWriteUnsupported, POSTCONDITION_ABORT_TEXT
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
    with pytest.raises(FalkorAtomicWriteUnsupported):
        list(result.data())  # Graphiti never reads these rows; anything that does fails closed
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
