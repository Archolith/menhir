"""Fact ended-by provenance: hook recording, pure planner, extra, and the real fork pass."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.edge_invalidation import EdgeInvalidationDecision, EdgeInvalidationReason
from graphiti_core.edges import EntityEdge
from graphiti_core.utils.maintenance.edge_operations import (
    apply_temporal_invalidation_with_hooks,
)

from menhir.infrastructure.fact_ended_by import (
    ENDED_BY_EDGE_ATTRIBUTES,
    ended_by_after_write_extra,
    ended_by_preserved_kwargs,
    plan_ended_by,
)
from menhir.infrastructure.graphiti_edge_invalidation import (
    AllowedEnding,
    InvalidationGuardState,
    MenhirEdgeInvalidationHook,
    invalidation_guard_state,
)

pytestmark = pytest.mark.unit

INVALIDATE = EdgeInvalidationDecision.INVALIDATE
KEEP = EdgeInvalidationDecision.KEEP
CONTRA = EdgeInvalidationReason.CONTRADICTION
NEWER = EdgeInvalidationReason.NEWER_CANDIDATE
OWN_END = EdgeInvalidationReason.OWN_END

EP = "ep-1"
T1 = datetime(2023, 1, 1, tzinfo=timezone.utc)
T2 = datetime(2023, 5, 20, tzinfo=timezone.utc)
T3 = datetime(2023, 6, 1, tzinfo=timezone.utc)
EXPIRED = datetime(2024, 1, 1, tzinfo=timezone.utc)
NS = "ns-1"


def _row(
    uuid: str,
    *,
    source: str = "s",
    target: str = "o",
    valid_at: Any = None,
    invalid_at: Any = None,
    expired_at: Any = None,
    episodes: Any = None,
    ended_by_reason: Any = None,
    ended_by_episode: Any = None,
    ended_by_edge: Any = None,
) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "source_uuid": source,
        "target_uuid": target,
        "valid_at": valid_at,
        "invalid_at": invalid_at,
        "expired_at": expired_at,
        "episodes": list(episodes) if episodes is not None else [],
        "ended_by_reason": ended_by_reason,
        "ended_by_episode": ended_by_episode,
        "ended_by_edge": ended_by_edge,
    }


def _allowed(
    reason: str,
    target: str,
    cause: str,
    *,
    cause_source: str = "s",
    cause_target: str = "o",
    was_expired: bool = False,
    invalid_before: Any = None,
) -> AllowedEnding:
    return AllowedEnding(
        reason=reason,
        target_edge_uuid=target,
        cause_edge_uuid=cause,
        cause_source_uuid=cause_source,
        cause_target_uuid=cause_target,
        target_was_expired=was_expired,
        target_invalid_at_before=invalid_before,
    )


class _FakeDriver:
    """Serves the hook's source and said lookups by uuid."""

    def __init__(
        self,
        sources: dict[str, str | None] | None = None,
        said: dict[tuple[str, str], Any] | None = None,
    ) -> None:
        self.sources = sources or {}
        self.said = said or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_query(self, cypher: str, **kw: Any) -> Any:
        self.calls.append((cypher, kw))
        if "reference_time" in cypher:
            namespaces = kw.get("tenant_namespaces") or ("",)
            group_id = namespaces[0] if namespaces else ""
            key = (kw.get("uuid"), group_id)
            if key in self.said:
                return SimpleNamespace(records=[{"said": self.said[key]}])
            return SimpleNamespace(records=[])
        if kw.get("uuid") not in self.sources:
            return SimpleNamespace(records=[])
        return SimpleNamespace(records=[{"source": self.sources[kw["uuid"]]}])


def _ns_edge(
    uuid: str,
    *,
    source: str = "s",
    target: str = "o",
    expired_at: Any = None,
    invalid_at: Any = None,
    group_id: str = NS,
) -> Any:
    return SimpleNamespace(
        uuid=uuid,
        source_node_uuid=source,
        target_node_uuid=target,
        expired_at=expired_at,
        invalid_at=invalid_at,
        group_id=group_id,
        fact=f"fact {uuid}",
    )


async def _decide(hook: Any, context: Any, state: Any) -> Any:
    token = invalidation_guard_state.set(state)
    try:
        return await hook.decide_edge_invalidation(context)
    finally:
        invalidation_guard_state.reset(token)


def _ctx(target: Any, cause: Any, reason: Any, *, target_is_new: bool = False) -> Any:
    return SimpleNamespace(
        target_edge=target,
        cause_edge=cause,
        reason=reason,
        target_is_new=target_is_new,
        episode=None,
    )


# ---- preserved kwargs ----


def test_ended_by_preserved_kwargs_adds_missing_names_in_order() -> None:
    assert ENDED_BY_EDGE_ATTRIBUTES == ("ended_by_reason", "ended_by_episode", "ended_by_edge")
    assert ended_by_preserved_kwargs({"preserved_edge_attributes": ("source",)}) == {
        "preserved_edge_attributes": (
            "source",
            "ended_by_reason",
            "ended_by_episode",
            "ended_by_edge",
        )
    }
    assert ended_by_preserved_kwargs(
        {"preserved_edge_attributes": ("ended_by_edge", "source", "ended_by_edge")}
    ) == {
        "preserved_edge_attributes": (
            "ended_by_edge",
            "source",
            "ended_by_reason",
            "ended_by_episode",
        )
    }
    assert ended_by_preserved_kwargs({}) == {
        "preserved_edge_attributes": ENDED_BY_EDGE_ATTRIBUTES
    }


# ---- 1. contradiction by a new edge ----


def test_contradiction_by_new_edge_full_link() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "C")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": "C",
        }
    ]


# ---- 2. contradiction resolved onto a stored duplicate ----


def test_contradiction_duplicate_links_stored_edge_never_extracted() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "S": _row("S", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "X-extracted")]
    rows = plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["S"])
    assert rows == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": "S",
        }
    ]
    assert rows[0]["ended_by_edge"] != "X-extracted"


# ---- 3. two qualifying stored edges ----


def test_contradiction_duplicate_two_qualifying_no_edge() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "S1": _row("S1", valid_at=T2, episodes=[EP]),
        "S2": _row("S2", source="o", target="s", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "X-extracted")]
    assert plan_ended_by(
        allowed, stored, episode_uuid=EP, published_edge_uuids=["S1", "S2"]
    ) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


# ---- 4. only date match has other endpoints ----


def test_contradiction_duplicate_date_match_other_endpoints_no_edge() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "S1": _row("S1", source="x", target="y", valid_at=T2, episodes=[EP]),
        "S2": _row("S2", valid_at=T1, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "X-extracted")]
    assert plan_ended_by(
        allowed, stored, episode_uuid=EP, published_edge_uuids=["S1", "S2"]
    ) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


# ---- 5. target still live ----


def test_target_still_live_nothing_written() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=None, episodes=["ep-old"]),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "C")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == []


# ---- 6. already expired, end did not move ----


def test_already_expired_end_did_not_move_nothing_written() -> None:
    stored = {
        "T": _row(
            "T",
            valid_at=T1,
            invalid_at=T2,
            expired_at=EXPIRED,
            episodes=["ep-old"],
            ended_by_reason="contradiction",
            ended_by_episode="ep-old",
            ended_by_edge="OLD",
        ),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [
        _allowed("contradiction", "T", "C", was_expired=True, invalid_before=T2)
    ]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == []


# ---- 7. already expired, end moved earlier ----


def test_already_expired_end_moved_link_replaced() -> None:
    stored = {
        "T": _row(
            "T",
            valid_at=T1,
            invalid_at=T2,
            expired_at=EXPIRED,
            episodes=["ep-old"],
            ended_by_reason="contradiction",
            ended_by_episode="ep-old",
            ended_by_edge="OLD",
        ),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [
        _allowed("contradiction", "T", "C", was_expired=True, invalid_before=T3)
    ]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": "C",
        }
    ]


def test_already_expired_end_moved_unproven_clears_old_link() -> None:
    stored = {
        "T": _row(
            "T",
            valid_at=T1,
            invalid_at=T2,
            expired_at=EXPIRED,
            episodes=["ep-old"],
            ended_by_reason="contradiction",
            ended_by_episode="ep-old",
            ended_by_edge="OLD",
        ),
        "C": _row("C", valid_at=T1, episodes=[EP]),
    }
    allowed = [
        _allowed("contradiction", "T", "C", was_expired=True, invalid_before=T3)
    ]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


def test_proven_link_already_named_writes_nothing() -> None:
    stored = {
        "T": _row(
            "T",
            valid_at=T1,
            invalid_at=T2,
            expired_at=EXPIRED,
            episodes=["ep-old"],
            ended_by_reason="contradiction",
            ended_by_episode=EP,
            ended_by_edge="C",
        ),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "C")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == []


# ---- 8. newer candidate ----


def test_newer_candidate_links_candidate() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "CAND": _row("CAND", valid_at=T2, episodes=["ep-old"]),
    }
    allowed = [_allowed("newer_candidate", "T", "CAND")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=[]) == [
        {
            "uuid": "T",
            "ended_by_reason": "newer_candidate",
            "ended_by_episode": EP,
            "ended_by_edge": "CAND",
        }
    ]


def test_newer_candidate_undated_target_no_edge() -> None:
    stored = {
        "T": _row("T", valid_at=None, invalid_at=None, expired_at=EXPIRED, episodes=["ep-old"]),
        "CAND": _row("CAND", valid_at=T2, episodes=["ep-old"]),
    }
    allowed = [_allowed("newer_candidate", "T", "CAND")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=[]) == [
        {
            "uuid": "T",
            "ended_by_reason": "newer_candidate",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


# ---- 9. two allowed causes, date-matching one wins whatever the order ----


@pytest.mark.parametrize("reverse", [False, True])
def test_two_allowed_causes_date_matching_wins(reverse: bool) -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "BAD": _row("BAD", valid_at=T1, episodes=[EP]),
        "GOOD": _row("GOOD", valid_at=T2, episodes=[EP]),
    }
    good = _allowed("newer_candidate", "T", "GOOD")
    bad = _allowed("newer_candidate", "T", "BAD")
    allowed = [bad, good] if reverse else [good, bad]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=[]) == [
        {
            "uuid": "T",
            "ended_by_reason": "newer_candidate",
            "ended_by_episode": EP,
            "ended_by_edge": "GOOD",
        }
    ]


# ---- 10. own_end ----


def test_own_end_for_stored_duplicate() -> None:
    stored = {
        "T": _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
        "X": _row("X", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("own_end", "T", "X")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["X"]) == [
        {
            "uuid": "T",
            "ended_by_reason": "own_end",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


def test_own_end_for_new_edge_never_asked() -> None:
    stored = {
        "N": _row("N", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=[EP]),
    }
    assert plan_ended_by([], stored, episode_uuid=EP, published_edge_uuids=["N"]) == [
        {
            "uuid": "N",
            "ended_by_reason": "own_end",
            "ended_by_episode": EP,
            "ended_by_edge": None,
        }
    ]


def test_own_end_not_written_for_other_episodes() -> None:
    stored = {
        "N": _row("N", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-other"]),
        "M": _row("M", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=[EP, "ep-other"]),
    }
    assert plan_ended_by([], stored, episode_uuid=EP, published_edge_uuids=["N", "M"]) == []


def test_own_end_not_written_when_reason_already_present() -> None:
    stored = {
        "N": _row(
            "N",
            valid_at=T1,
            invalid_at=T2,
            expired_at=EXPIRED,
            episodes=[EP],
            ended_by_reason="contradiction",
            ended_by_episode="ep-old",
            ended_by_edge="OLD",
        ),
    }
    assert plan_ended_by([], stored, episode_uuid=EP, published_edge_uuids=["N"]) == []


# ---- 11. dates across driver types ----


@pytest.mark.parametrize(
    ("cause_valid", "target_invalid"),
    [
        (T2, "2023-05-20T00:00:00Z"),
        ("2023-05-20T02:00:00+02:00", T2),
        (T2.astimezone(timezone(timedelta(hours=2))), "2023-05-20T00:00:00+00:00"),
        ("2023-05-20T00:00:00+00:00", T2.astimezone(timezone(timedelta(hours=-5)))),
    ],
)
def test_dates_equal_across_driver_types_match(cause_valid: Any, target_invalid: Any) -> None:
    stored = {
        "T": _row(
            "T", valid_at=T1, invalid_at=target_invalid, expired_at=EXPIRED, episodes=["ep-old"]
        ),
        "CAND": _row("CAND", valid_at=cause_valid, episodes=["ep-old"]),
    }
    allowed = [_allowed("newer_candidate", "T", "CAND")]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=[]) == [
        {
            "uuid": "T",
            "ended_by_reason": "newer_candidate",
            "ended_by_episode": EP,
            "ended_by_edge": "CAND",
        }
    ]


def test_changed_check_compares_dates_across_types() -> None:
    stored = {
        "T": _row(
            "T",
            valid_at=T1,
            invalid_at="2023-05-20T02:00:00+02:00",
            expired_at=EXPIRED,
            episodes=["ep-old"],
            ended_by_reason="contradiction",
            ended_by_episode="ep-old",
            ended_by_edge="OLD",
        ),
        "C": _row("C", valid_at=T2, episodes=[EP]),
    }
    allowed = [_allowed("contradiction", "T", "C", was_expired=True, invalid_before=T2)]
    assert plan_ended_by(allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == []


# ---- 12. hook recording ----


async def test_hook_records_before_mutation_and_record_is_unchanged() -> None:
    target = _ns_edge("T", source="ts", target="to", expired_at=None, invalid_at=T1)
    cause = _ns_edge("C", source="cs", target="co")
    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    result = await _decide(
        hook, _ctx(target, cause, CONTRA, target_is_new=True), state
    )
    assert result is INVALIDATE
    assert len(state.allowed) == 1
    record = state.allowed[0]
    assert record.reason == "contradiction"
    assert record.target_edge_uuid == "T"
    assert record.cause_edge_uuid == "C"
    assert record.cause_source_uuid == "cs"
    assert record.cause_target_uuid == "co"
    assert record.target_was_expired is False
    assert record.target_invalid_at_before == T1
    target.expired_at = EXPIRED
    target.invalid_at = T3
    cause.uuid = "mutated"
    cause.source_node_uuid = "mutated-s"
    cause.target_node_uuid = "mutated-o"
    assert state.allowed[0].target_was_expired is False
    assert state.allowed[0].target_invalid_at_before == T1
    assert state.allowed[0].cause_edge_uuid == "C"
    assert state.allowed[0].cause_source_uuid == "cs"
    assert state.allowed[0].cause_target_uuid == "co"


async def test_hook_records_nothing_on_keep() -> None:
    state = InvalidationGuardState(owner="o", source="claude-code")
    hook = MenhirEdgeInvalidationHook(_FakeDriver({"T": "user"}))
    result = await _decide(
        hook, _ctx(_ns_edge("T"), _ns_edge("C"), CONTRA), state
    )
    assert result is KEEP
    assert state.allowed == []
    assert len(state.kept) == 1


async def test_hook_malformed_cause_still_invalidates() -> None:
    class BadCause:
        @property
        def uuid(self) -> str:
            raise RuntimeError("boom")

        @property
        def source_node_uuid(self) -> str:
            raise RuntimeError("boom")

        @property
        def target_node_uuid(self) -> str:
            raise RuntimeError("boom")

    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    result = await _decide(
        hook, _ctx(_ns_edge("T"), BadCause(), CONTRA, target_is_new=True), state
    )
    assert result is INVALIDATE
    assert state.allowed == []


async def test_hook_missing_cause_fields_still_invalidates_and_records_empty() -> None:
    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    result = await _decide(
        hook, _ctx(_ns_edge("T"), SimpleNamespace(), CONTRA, target_is_new=True), state
    )
    assert result is INVALIDATE
    assert len(state.allowed) == 1
    assert state.allowed[0].cause_edge_uuid == ""
    assert state.allowed[0].cause_source_uuid == ""


# ---- 13. extra function ----


class _FakeTx:
    """Sync tx shape ``_tx_run`` drives: ``execute(query, params)`` returns row dicts."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "SET" in query:
            return []
        return list(self.rows)


async def test_extra_skips_read_and_write_when_nothing_to_read() -> None:
    state = InvalidationGuardState(owner="o", source="user")
    extra = ended_by_after_write_extra(state)
    tx = _FakeTx()
    await extra(tx, episode_uuid=EP, entity_edge_uuids=[])
    assert tx.calls == []


async def test_extra_one_read_one_write_and_collects_allowed_at_call_time() -> None:
    state = InvalidationGuardState(owner="o", source="user")
    extra = ended_by_after_write_extra(state)
    state.allowed.append(_allowed("newer_candidate", "T", "CAND"))
    tx = _FakeTx(
        [
            _row("T", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=["ep-old"]),
            _row("CAND", valid_at=T2, episodes=["ep-old"]),
        ]
    )
    await extra(tx, episode_uuid=EP, entity_edge_uuids=[])
    assert len(tx.calls) == 2
    read_query, read_params = tx.calls[0]
    assert "UNWIND $uuids AS u MATCH (a)-[r:RELATES_TO {uuid: u}]->(b)" in read_query
    assert "r.uuid AS uuid" in read_query
    assert "a.uuid AS source_uuid" in read_query
    assert "b.uuid AS target_uuid" in read_query
    assert "r.valid_at AS valid_at" in read_query
    assert "r.invalid_at AS invalid_at" in read_query
    assert "r.expired_at AS expired_at" in read_query
    assert "r.episodes AS episodes" in read_query
    assert "r.ended_by_reason AS ended_by_reason" in read_query
    assert "r.ended_by_episode AS ended_by_episode" in read_query
    assert "r.ended_by_edge AS ended_by_edge" in read_query
    assert "datetime()" not in read_query
    assert set(read_params["uuids"]) == {"T", "CAND"}
    write_query, write_params = tx.calls[1]
    assert (
        "UNWIND $rows AS row MATCH (a)-[r:RELATES_TO {uuid: row.uuid}]->(b) "
        "SET r.ended_by_reason = row.ended_by_reason, "
        "r.ended_by_episode = row.ended_by_episode, r.ended_by_edge = row.ended_by_edge"
        in write_query
    )
    assert write_params == {
        "rows": [
            {
                "uuid": "T",
                "ended_by_reason": "newer_candidate",
                "ended_by_episode": EP,
                "ended_by_edge": "CAND",
            }
        ]
    }


async def test_extra_no_write_when_plan_empty() -> None:
    state = InvalidationGuardState(owner="o", source="user")
    state.allowed.append(_allowed("contradiction", "T", "C"))
    tx = _FakeTx(
        [
            _row("T", valid_at=T1, invalid_at=T2, expired_at=None, episodes=["ep-old"]),
            _row("C", valid_at=T2, episodes=[EP]),
        ]
    )
    extra = ended_by_after_write_extra(state)
    await extra(tx, episode_uuid=EP, entity_edge_uuids=["C"])
    assert len(tx.calls) == 1
    assert "SET" not in tx.calls[0][0]
    assert set(tx.calls[0][1]["uuids"]) == {"T", "C"}


async def test_extra_reads_published_for_own_end_without_allowed() -> None:
    state = InvalidationGuardState(owner="o", source="user")
    tx = _FakeTx(
        [_row("N", valid_at=T1, invalid_at=T2, expired_at=EXPIRED, episodes=[EP])]
    )
    extra = ended_by_after_write_extra(state)
    await extra(tx, episode_uuid=EP, entity_edge_uuids=["N"])
    assert len(tx.calls) == 2
    assert tx.calls[0][1] == {"uuids": ["N"]}
    assert tx.calls[1][1] == {
        "rows": [
            {
                "uuid": "N",
                "ended_by_reason": "own_end",
                "ended_by_episode": EP,
                "ended_by_edge": None,
            }
        ]
    }


# ---- 14. real fork pass ----


def _entity_edge(
    uuid: str,
    *,
    valid_at: Any = None,
    invalid_at: Any = None,
    expired_at: Any = None,
    episodes: Any = None,
    source: str = "s",
    target: str = "o",
) -> EntityEdge:
    return EntityEdge(
        uuid=uuid,
        group_id=NS,
        source_node_uuid=source,
        target_node_uuid=target,
        created_at=T1,
        name="LIVES_IN",
        fact=f"fact {uuid}",
        episodes=list(episodes) if episodes is not None else [],
        valid_at=valid_at,
        invalid_at=invalid_at,
        expired_at=expired_at,
    )


def _row_from_edge(edge: EntityEdge, *, episodes: Any = None) -> dict[str, Any]:
    return _row(
        edge.uuid,
        source=edge.source_node_uuid,
        target=edge.target_node_uuid,
        valid_at=edge.valid_at,
        invalid_at=edge.invalid_at,
        expired_at=edge.expired_at,
        episodes=list(edge.episodes) if episodes is None else episodes,
    )


async def _run_fork(
    state: InvalidationGuardState,
    hook: Any,
    resolved: EntityEdge,
    candidates: list[EntityEdge],
    extracted: EntityEdge,
) -> list[EntityEdge]:
    token = invalidation_guard_state.set(state)
    try:
        return await apply_temporal_invalidation_with_hooks(
            resolved,
            candidates,
            extracted,
            None,
            edge_invalidation_hook=hook,
        )
    finally:
        invalidation_guard_state.reset(token)


async def test_fork_new_edge_contradiction_then_plan() -> None:
    stored_target = _entity_edge("T", valid_at=T1, episodes=["ep-old"])
    new_edge = _entity_edge("C", valid_at=T2, episodes=[EP])
    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    invalidated = await _run_fork(state, hook, new_edge, [stored_target], new_edge)
    assert [edge.uuid for edge in invalidated] == ["T"]
    assert stored_target.invalid_at == T2
    assert stored_target.expired_at is not None
    assert [(a.reason, a.target_edge_uuid, a.cause_edge_uuid) for a in state.allowed] == [
        ("contradiction", "T", "C")
    ]
    stored = {
        "T": _row_from_edge(stored_target),
        "C": _row_from_edge(new_edge),
    }
    assert plan_ended_by(state.allowed, stored, episode_uuid=EP, published_edge_uuids=["C"]) == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": "C",
        }
    ]


async def test_fork_duplicate_contradiction_then_plan_links_stored_duplicate() -> None:
    stored_target = _entity_edge("T", valid_at=T1, episodes=["ep-old"])
    duplicate = _entity_edge("S", valid_at=T2, episodes=[EP])
    extracted = _entity_edge("X-extracted", valid_at=T3, episodes=[EP])
    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    invalidated = await _run_fork(state, hook, duplicate, [stored_target], extracted)
    assert [edge.uuid for edge in invalidated] == ["T"]
    assert stored_target.invalid_at == T2
    assert stored_target.expired_at is not None
    assert [(a.reason, a.target_edge_uuid, a.cause_edge_uuid) for a in state.allowed] == [
        ("contradiction", "T", "X-extracted")
    ]
    stored = {
        "T": _row_from_edge(stored_target),
        "S": _row_from_edge(duplicate),
    }
    rows = plan_ended_by(state.allowed, stored, episode_uuid=EP, published_edge_uuids=["S"])
    assert rows == [
        {
            "uuid": "T",
            "ended_by_reason": "contradiction",
            "ended_by_episode": EP,
            "ended_by_edge": "S",
        }
    ]
    assert rows[0]["ended_by_edge"] != "X-extracted"


async def test_fork_newer_candidate_then_plan() -> None:
    resolved = _entity_edge("R", valid_at=T1, episodes=[EP])
    candidate = _entity_edge("CAND", valid_at=T2, episodes=["ep-old"])
    state = InvalidationGuardState(owner="o", source="user")
    hook = MenhirEdgeInvalidationHook(_FakeDriver())
    invalidated = await _run_fork(state, hook, resolved, [candidate], resolved)
    assert invalidated == []
    assert resolved.invalid_at == T2
    assert resolved.expired_at is not None
    assert [(a.reason, a.target_edge_uuid, a.cause_edge_uuid) for a in state.allowed] == [
        ("newer_candidate", "R", "CAND")
    ]
    stored = {
        "R": _row_from_edge(resolved),
        "CAND": _row_from_edge(candidate),
    }
    assert plan_ended_by(state.allowed, stored, episode_uuid=EP, published_edge_uuids=["R"]) == [
        {
            "uuid": "R",
            "ended_by_reason": "newer_candidate",
            "ended_by_episode": EP,
            "ended_by_edge": "CAND",
        }
    ]


# --- flag and client wiring --------------------------------------------------------------------


class _NativeWithFence:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.driver = SimpleNamespace()

    async def add_episode(
        self, *, publish_fence: Any = None, new_episode_uuid: str | None = None, **_kwargs: Any
    ) -> Any:
        self.kwargs = {"publish_fence": publish_fence}
        return SimpleNamespace(episode=SimpleNamespace(uuid=EP), edges=[])


async def _fence_extras(mode: str) -> list[Any]:
    from menhir.infrastructure.graphiti_client import GraphitiClient
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    native = _NativeWithFence()
    client = GraphitiClient(client=native, fact_ended_by_mode=mode)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    fence = MenhirPublishFence(ClaimFence("q", "w", now, "ns", "twin"), GateFence(0))
    await client.add_episode(
        name="t", episode_body="x", source_description="u", reference_time=now,
        group_id="g", new_episode_uuid="twin", publish_fence=fence,
    )
    return list(native.kwargs["publish_fence"].after_write_extras)


async def test_flag_off_adds_no_extra() -> None:
    extras = await _fence_extras("off")
    assert not any(
        getattr(extra, "__qualname__", "").startswith("ended_by_after_write_extra")
        for extra in extras
    )


async def test_flag_on_adds_the_extra_after_the_anchored_time_extra() -> None:
    off = await _fence_extras("off")
    on = await _fence_extras("on")
    assert len(on) == len(off) + 1
    assert on[-1].__qualname__.startswith("ended_by_after_write_extra")
    assert [e.__qualname__ for e in on[:-1]] == [e.__qualname__ for e in off]
    assert "_anchored_time_extra" in on[0].__qualname__


class _CapturingGraphiti:
    last_kwargs: dict[str, Any] = {}

    def __init__(
        self, uri: Any = None, *, edge_expiry_hook: Any = None,
        preserved_edge_attributes: Any = None, **kwargs: Any,
    ) -> None:
        type(self).last_kwargs = {
            "edge_expiry_hook": edge_expiry_hook,
            "preserved_edge_attributes": preserved_edge_attributes,
            **kwargs,
        }
        self.concurrent_ingestion = None


def _constructor_kwargs(monkeypatch: pytest.MonkeyPatch, mode: str) -> dict[str, Any]:
    from menhir.config import MemorySettings
    from menhir.infrastructure.graphiti_client import GraphitiClient

    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_client_construction.Graphiti", _CapturingGraphiti
    )
    wrapper = GraphitiClient.from_settings_with_capabilities(
        MemorySettings(fact_ended_by_mode=mode), graph_driver=object()
    )
    assert wrapper.fact_ended_by_mode == mode
    return _CapturingGraphiti.last_kwargs


def test_constructor_kwargs_unchanged_with_flag_off_and_extended_with_it_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off = _constructor_kwargs(monkeypatch, "off")
    on = _constructor_kwargs(monkeypatch, "on")
    off_names = tuple(off["preserved_edge_attributes"])
    on_names = tuple(on["preserved_edge_attributes"])
    assert not set(ENDED_BY_EDGE_ATTRIBUTES) & set(off_names)
    assert on_names == off_names + ENDED_BY_EDGE_ATTRIBUTES
    assert "source" in on_names
    assert any(name.startswith("time_") for name in on_names)
    assert set(on) == set(off)


def test_ended_by_preserved_kwargs_keeps_order_and_adds_no_duplicates() -> None:
    base = {"preserved_edge_attributes": ("source", "ended_by_edge", "time_anchor_ref")}
    assert ended_by_preserved_kwargs(base) == {
        "preserved_edge_attributes": (
            "source", "ended_by_edge", "time_anchor_ref", "ended_by_reason", "ended_by_episode",
        )
    }


def test_settings_flag_default_parse_and_reject(monkeypatch: pytest.MonkeyPatch) -> None:
    from menhir.config import MemorySettings

    monkeypatch.delenv("MENHIR_FACT_ENDED_BY", raising=False)
    assert MemorySettings.from_env().fact_ended_by_mode == "off"
    monkeypatch.setenv("MENHIR_FACT_ENDED_BY", " ON ")
    assert MemorySettings.from_env().fact_ended_by_mode == "on"
    monkeypatch.setenv("MENHIR_FACT_ENDED_BY", "maybe")
    with pytest.raises(ValueError, match="MENHIR_FACT_ENDED_BY"):
        MemorySettings.from_env()


# --- erasure statement text --------------------------------------------------------------------

_REMOVE_ENDED_BY = "REMOVE x.ended_by_reason, x.ended_by_episode, x.ended_by_edge"


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_derived_erasure_statements_clear_ended_by_on_survivors(engine: str) -> None:
    from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
    from menhir.infrastructure.memory_queries import MemoryQueryRepository as Repo

    dialect = NEO4J if engine == "neo4j" else FALKOR
    scoped = [Repo._derived_edge_call(dialect), Repo._derived_edge_only_scoped_statement(dialect)]
    unscoped = Repo._derived_edge_only_statement(dialect)
    for text in (*scoped, unscoped):
        assert "__" not in text.replace("__typename", "")
        assert "en.ended_by_episode IN $erased_uuids" in text
        assert "en.ended_by_edge IN edges_deleted_uuids" in text
        assert _REMOVE_ENDED_BY in " ".join(text.split())
    for text in scoped:
        assert "= $namespace_key" in text.split("en.ended_by_edge IN edges_deleted_uuids")[1].split(
            "FOREACH"
        )[0]
    assert "$namespace_key" not in unscoped.split("en.ended_by_edge IN edges_deleted_uuids")[1].split(
        "FOREACH"
    )[0]


def test_namespace_rebuild_edge_statement_clears_ended_by_on_survivors() -> None:
    from menhir.infrastructure.namespace_rebuild_erase import EDGE_CYPHER

    flat = " ".join(EDGE_CYPHER.split())
    assert "__" not in flat
    assert "en.ended_by_episode = $node_uuid OR en.ended_by_edge IN dead_uuids" in flat
    assert "REMOVE x.ended_by_reason, x.ended_by_episode, x.ended_by_edge" in flat
    assert "RETURN dead_uuids, live_n, size(conflicts) AS conflicts_deleted" in flat
    assert flat.index("DELETE x") < flat.index("REMOVE x.ended_by_reason")


async def test_ended_by_is_skipped_in_a_composed_falkor_publish(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A composed Falkor publish cannot return rows, so a read there would fail every publish.
    The extra must record nothing on the command and say so once."""
    from menhir.infrastructure import fact_ended_by
    from menhir.infrastructure.falkor_publish import PublishCapture

    monkeypatch.setattr(fact_ended_by, "_FALKOR_UNSUPPORTED_WARNED", False)
    capture = PublishCapture(object(), dict)
    extra = ended_by_after_write_extra(InvalidationGuardState(owner="t", source="user"))
    with caplog.at_level("WARNING"):
        await extra(capture, episode_uuid=EP, entity_edge_uuids=["edge-1"])
        await extra(capture, episode_uuid=EP, entity_edge_uuids=["edge-2"])

    assert capture.plan.steps == []
    assert caplog.text.count("not supported on FalkorDBLite") == 1
