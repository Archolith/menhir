"""Live read-path proof on both graph backends."""

from __future__ import annotations

import faulthandler
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.core.runtime import start_runtime, stop_runtime
from menhir.mcp.tools.ingest.delete_memory import DeleteMemoryTool
from tests._erasure_read_paths import (
    A_CANARIES,
    A_WAKE,
    BACKENDS,
    CANARY_A_COMPRESSED,
    CANARY_A_FACT,
    CANARY_A_MERGED,
    CANARY_A_RAW,
    CANARY_A_TYPED,
    CANARY_B,
    CANARY_SUGGESTED,
    SUGGESTED_VALUE,
    WAKE_ATTRIBUTE,
    RuntimeHarness,
    build_script,
    build_settings,
    entity_properties,
    episode_contents,
    namespace_facts,
    settle_recall,
)
from tests._erasure_read_paths_erase import Leak, _scan, run_erase_test
from tests._erasure_read_paths_readers import flag_holder
from tests._erasure_read_paths_suggestion import (
    SUGGESTION_READERS,
    approve_suggestion,
    review_reply,
)
from tests._erasure_read_paths_tables import NOT_APPLICABLE, READER_TABLES, error_lines
from tests._erasure_read_paths_writers import (
    WriteIds,
    compression_rules,
    scalar_state_views,
    typed_assertions,
    write_all,
)
from tests.e2e._harness.scripted_provider import scripted_model

pytestmark = [pytest.mark.online]

#: A canaries each reader returns before the erase; filled from a live run.
#: The same table holds on Neo4j and FalkorDBLite. ``_CONFLICTED`` is the holder in an
#: unresolved conflict: recall drops its fact and merged text. A free holder keeps
#: them, and its flagged readers return the merged text alone.
_EPISODE = {CANARY_A_RAW, CANARY_A_TYPED}
_FACTS = {CANARY_A_FACT, CANARY_A_MERGED}
_BOTH = _EPISODE | _FACTS
_CONFLICTED: dict[str, set[str]] = {
    "mcp:build_context": _EPISODE,
    "mcp:get_entity_profile": _FACTS,
    "mcp:get_provenance": _EPISODE,
    "mcp:get_scalar_view_items": {CANARY_A_TYPED},
    "mcp:list_conflicts": _FACTS,
    "mcp:list_entities": {CANARY_A_FACT},
    "mcp:list_namespace_memories": _EPISODE,
    "mcp:read_flagged_memories": {CANARY_A_COMPRESSED},
    "mcp:recall_context_memories": _BOTH | {CANARY_A_TYPED},
    "mcp:recall_history": _EPISODE,
    "mcp:recall_memories": _EPISODE,
    "mcp:recall_memories_invalidated": _EPISODE,
    "mcp:recall_timeline": _BOTH | {CANARY_A_TYPED},
    "mcp:review_inbox": {CANARY_A_FACT},
    "mcp:view_entropy": {CANARY_A_TYPED},
    "resource:memory://node/{node_uuid}": _EPISODE | {CANARY_A_MERGED, CANARY_A_COMPRESSED},
    "resource:memory://recent": _BOTH,
    "resource:memory://scope/{scope}": _BOTH,
    # Returns entities without their source episodes, and recall hides a conflicted one.
    "resource:memory://search/{term}": set(),
    "resource:memory://type/{memory_type}": _FACTS | {CANARY_A_TYPED},
    "rest:bootstrap_context": _BOTH | {CANARY_A_TYPED},
    "rest:bootstrap_flagged": {CANARY_A_MERGED, CANARY_A_COMPRESSED},
    "rest:context": _EPISODE,
    "rest:entity_profile": _FACTS,
    "rest:list_entities": {CANARY_A_FACT},
    "rest:recall": _EPISODE,
    "rest:recall_history": _EPISODE,
    "rest:recall_timeline": _BOTH | {CANARY_A_TYPED},
    "rest:scalar_authority_contributors": {CANARY_A_TYPED},
    "rest:scalar_view_items": {CANARY_A_TYPED},
    "rest:views": {CANARY_A_TYPED},
}
EXPECTED: dict[bool, dict[str, set[str]]] = {
    True: _CONFLICTED,
    False: _CONFLICTED
    | {
        "mcp:build_context": _BOTH,
        "mcp:read_flagged_memories": {CANARY_A_MERGED},
        "mcp:recall_memories": _BOTH,
        "mcp:recall_memories_invalidated": _BOTH,
        "resource:memory://node/{node_uuid}": _EPISODE | {CANARY_A_MERGED},
        "resource:memory://search/{term}": {CANARY_A_MERGED},
        "rest:bootstrap_flagged": {CANARY_A_MERGED},
        "rest:context": _BOTH,
        "rest:recall": _BOTH,
    },
}


@pytest.fixture
def record_queries(request: pytest.FixtureRequest) -> bool:
    """The opt-in query log: on for the conflicted holder, off (the default) otherwise.

    With it on, the erase reports itself incomplete; with it off, the reply states its counts.
    """
    return "holder_conflict" in request.fixturenames and request.getfixturevalue("holder_conflict")


@pytest.fixture(params=BACKENDS)
async def erasure_runtime(
    request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_queries: bool
):
    # pytest.ini dumps every stack at 58 s, and dumping threads that are running can crash the
    # interpreter. These tests normally take about that long and have their own limit.
    faulthandler.cancel_dump_traceback_later()
    backend = request.param
    if backend == "falkor":
        pytest.importorskip("redislite.falkordb_client")
    else:
        request.getfixturevalue("test_neo4j_repo")
    script = build_script(*compression_rules())
    with scripted_model(script) as model:
        settings = build_settings(
            backend, model.base_url, tmp_path, monkeypatch, record_queries=record_queries
        )
        ctx = await start_runtime(settings)
        try:
            yield RuntimeHarness(
                ctx=ctx,
                backend=backend,
                namespace=f"erasure-{uuid4().hex[:10]}",
                script=script,
                record_queries=record_queries,
            )
        finally:
            await stop_runtime()


@pytest.fixture(params=[False, True], ids=["free_holder", "conflicted_holder"])
def holder_conflict(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


@pytest.fixture
async def holder_runtime(
    erasure_runtime: RuntimeHarness, holder_conflict: bool
) -> RuntimeHarness:
    """The backend runtime with the holder free of conflict, and in an unresolved one."""
    return replace(erasure_runtime, holder_conflict=holder_conflict)


@pytest.mark.timeout(180)
async def test_memory_kinds_exist(erasure_runtime: RuntimeHarness) -> None:
    harness = erasure_runtime
    ids = await write_all(harness)

    contents = episode_contents(harness.ctx, harness.namespace)
    assert CANARY_A_RAW in contents[ids.twin_a]
    assert CANARY_B in contents[ids.twin_b]

    facts = namespace_facts(harness.ctx, harness.namespace)
    assert any(CANARY_A_FACT in fact for fact in facts), facts
    assert any(CANARY_B in fact for fact in facts), facts

    survivor = entity_properties(harness.ctx, ids.holder_uuid)
    stored = " ".join(str(value) for value in survivor.values())
    assert CANARY_A_MERGED in stored, survivor

    holder_text = str(survivor.get("content") or "") + str(survivor.get("summary") or "")
    assert CANARY_A_COMPRESSED in holder_text, survivor

    assertions = typed_assertions(harness.ctx, harness.namespace)
    anchored_a = [row for row in assertions if row["anchor"] == ids.turn_a]
    assert any(CANARY_A_TYPED in row["span"] for row in anchored_a), assertions
    assert ids.assertion_a in {row["id"] for row in anchored_a}, assertions
    anchored_b = [row for row in assertions if row["anchor"] == ids.turn_b]
    assert any(CANARY_B in row["span"] for row in anchored_b), assertions

    views = scalar_state_views(harness.ctx, ids.subject_uuid)
    assert {row["view"] for row in views} == set(ids.view_uuids), views
    [wake] = [row for row in views if row["attribute"] == WAKE_ATTRIBUTE]
    assert str(wake["value"]) == A_WAKE, wake
    assert set(wake["contributors"]) == {ids.assertion_a, ids.assertion_b}, wake


def _format_observed(observed: dict[str, set[str]]) -> str:
    """Print observed canaries sorted by reader key, one reader per line."""
    return "\n".join(f"    {key!r}: {observed[key]!r}," for key in sorted(observed))


async def sweep(harness: RuntimeHarness, ids: WriteIds, stage: str) -> dict[str, str]:
    """Call every reader of every table in turn and collect its reply by key."""
    replies: dict[str, str] = {}
    failures: list[str] = []
    for prefix, table in READER_TABLES:
        for name, reader in table.items():
            key = f"{prefix}{name}"
            try:
                reply = await reader(harness, ids)
                await settle_recall(harness)
            except Exception as exc:
                detail = str(exc)[:300]
                failures.append(f"{stage} {key}: {type(exc).__name__}: {detail}")
                continue
            failures += [f"{stage} {key}: {line[:300]}" for line in error_lines(reply)]
            replies[key] = reply
    assert not failures, "\n".join(failures)
    return replies


@pytest.mark.timeout(180)
async def test_readers_return_memory_text_before_erase(
    holder_runtime: RuntimeHarness,
) -> None:
    harness = holder_runtime
    ids = await write_all(harness)
    await flag_holder(harness, ids)
    replies = await sweep(harness, ids, "before")
    observed = {
        key: {canary for canary in A_CANARIES if canary in reply.lower()}
        for key, reply in replies.items()
    }
    for key in NOT_APPLICABLE:
        assert not observed[key], (
            f"NOT_APPLICABLE reader returned an A canary: {key}: "
            f"{observed[key]!r} ({NOT_APPLICABLE[key]})"
        )
    applicable = {key: value for key, value in observed.items() if key not in NOT_APPLICABLE}
    assert applicable == EXPECTED[harness.holder_conflict], (
        "reader A canaries changed; copy observed into EXPECTED:\n"
        f"{_format_observed(observed)}"
    )
    empty = sorted(key for key in applicable if not any(table[key] for table in EXPECTED.values()))
    assert not empty, f"readers return no A canary with either holder: {empty}"


@pytest.mark.timeout(180)
async def test_erase_removes_memory_from_every_read_path(
    holder_runtime: RuntimeHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = holder_runtime
    leaks = await run_erase_test(
        harness, tmp_path, monkeypatch, EXPECTED[harness.holder_conflict], NOT_APPLICABLE
    )
    assert not leaks, "\n".join(
        f"{stage} | {reader} | {canary} | {context}"
        for stage, reader, canary, context in leaks
    )


def _returning(replies: dict[str, str], text: str) -> set[str]:
    return {key for key, reply in replies.items() if text in reply.lower()}


@pytest.mark.timeout(180)
@pytest.mark.parametrize("form", ["entity", "mention"])
async def test_erase_removes_an_approved_suggestion_from_every_read_path(
    erasure_runtime: RuntimeHarness, tmp_path: Path, form: str
) -> None:
    """Erasing the evidence of an approved suggestion leaves nothing of it to read (#1974)."""
    harness = replace(erasure_runtime, holder_conflict=False)
    repo = harness.ctx.built.neo4j
    marks = (CANARY_SUGGESTED, str(SUGGESTED_VALUE))
    ids = await write_all(harness)
    suggestion = await approve_suggestion(harness, ids, form)
    views = [str(row["view"]) for row in scalar_state_views(harness.ctx, ids.holder_uuid)]
    assert views, "the approval built no View"
    ids = replace(ids, view_uuids=(*ids.view_uuids, *views))

    before = await sweep(harness, ids, "before")
    for mark in marks:
        assert SUGGESTION_READERS[form] <= _returning(before, mark), (
            mark, sorted(_returning(before, mark))
        )
    stored: list[Leak] = []
    _scan("before", repo, tmp_path, stored, marks)
    assert any(".candidate_structured" in reader for _s, reader, _c, _x in stored), stored

    reply = await DeleteMemoryTool().endpoint(
        node_uuid=suggestion.evidence, namespace=harness.namespace
    )

    leaks: list[Leak] = []
    _scan("scan", repo, tmp_path, leaks, marks)
    after = await sweep(harness, ids, "after")
    after["delete_memory"] = reply
    after["review_candidate"] = await review_reply(harness, suggestion.candidate)
    for mark in marks:
        leaks += [("after", key, mark, after[key][:300]) for key in sorted(_returning(after, mark))]
    _scan("scan_after_reads", repo, tmp_path, leaks, marks)
    assert not leaks, "\n".join(" | ".join(leak) for leak in leaks)
    # The other memories of the same entity are still there.
    for canary in (CANARY_A_RAW, CANARY_B):
        assert canary in after["mcp:recall_memories"].lower()
