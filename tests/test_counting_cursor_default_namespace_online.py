"""The counting cursor of the default namespace, whose turns are stored under three spellings (#1787).

Both engines. FalkorDB stops when a blank value is stored in a property with a UNIQUE constraint,
and the counting cursor used to store one for the default namespace.
"""

# ruff: noqa: F811

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.falkor import encode_instant
from tests.test_erase_blanks_view_text_online import (  # noqa: F401
    PATHS,
    _create_subject_entity,
    _record_assertion,
    case,
    engine,
    store,
    views,
)

pytestmark = pytest.mark.online

_T0 = datetime(2026, 7, 1, tzinfo=UTC)
_AT = "2026-07-20T00:00:00+00:00"
_SPELLINGS: dict[str, str | None] = {"named": "default", "blank": "", "none": None}


def _iso(minute: int) -> str:
    return (_T0 + timedelta(minutes=minute)).isoformat()


def _turn(case: SimpleNamespace, turn_id: str, minute: int, namespace: str | None) -> None:
    at = _T0 + timedelta(minutes=minute)
    case.store.execute(
        "CREATE (t:TurnEvidence {turn_id: $t, role: 'user', declarant: 'user', "
        "text: 'I went to the gym', recorded_at: $at}) SET t.namespace = $ns",
        params={"t": turn_id, "ns": namespace,
                "at": encode_instant(at) if case.engine == "falkor" else at},
    )


def _scalar(case: SimpleNamespace, namespace: str, turn_id: str, minute: int) -> None:
    # Twice: a second pass must find the first one's cursors.
    for _ in range(2):
        case.adapter.advance_scalar_cursor(
            namespace, cursor_at=_iso(minute), cursor_uuid=turn_id, perceiver_version="v1", at=_AT
        )


def _count(case: SimpleNamespace, namespace: str, turn_id: str, minute: int) -> dict[str, Any]:
    claim = case.adapter.claim_counting_namespace(
        namespace, run_id="run-1", lease_seconds=600, now=_AT
    )
    assert claim is not None
    fence = {"run_id": "run-1", "incarnation": claim["incarnation"]}
    case.adapter.advance_counting_cursor(
        namespace, cursor_at=_iso(minute), cursor_uuid=turn_id, perceiver_version="v1", at=_AT,
        epoch=claim["epoch"], **fence,
    )
    assert case.adapter.renew_counting_claim(
        namespace, epoch=claim["epoch"], lease_seconds=600, now=_AT, **fence
    )
    case.adapter.release_counting_claim(namespace, **fence)
    return dict(claim)


def _unread(case: SimpleNamespace, namespace: str) -> list[str]:
    rows = case.adapter.load_next_counting_batch(
        namespace, perceiver_version="v1", scalar_perceiver_version="v1", limit=100
    )
    return [str(row["uuid"]) for row in rows]


def _dirty(case: SimpleNamespace) -> list[str]:
    return list(case.adapter.list_counting_dirty_namespaces(
        perceiver_version="v1", scalar_perceiver_version="v1", limit=100
    ))


def _marks(case: SimpleNamespace, label: str = "CountingConsolidationWatermark") -> list[str]:
    rows = case.store.execute(f"MATCH (w:{label}) RETURN w.group_id AS g")
    return sorted(str(row["g"]) for row in rows)


def test_each_spelling_is_read_once(case: SimpleNamespace) -> None:
    for minute, (name, spelling) in enumerate(_SPELLINGS.items(), start=1):
        _turn(case, name, minute, spelling)
    _turn(case, "other", 1, case.keep_ns)
    _scalar(case, "default", "none", 3)
    _scalar(case, case.keep_ns, "other", 1)
    assert _unread(case, "default") == ["named", "blank", "none"]
    assert sorted(_dirty(case)) == sorted(["default", case.keep_ns])

    _count(case, "default", "none", 3)

    assert _unread(case, "default") == []
    assert _dirty(case) == [case.keep_ns]  # the other namespace has its own place
    before = _marks(case)
    _count(case, "default", "none", 3)
    assert _marks(case) == before


@pytest.mark.parametrize("spelling", _SPELLINGS)
def test_only_a_new_turn_is_read_after_that(case: SimpleNamespace, spelling: str) -> None:
    for minute, (name, stored) in enumerate(_SPELLINGS.items(), start=1):
        _turn(case, name, minute, stored)
    _scalar(case, "default", "none", 3)
    _count(case, "default", "none", 3)

    _turn(case, "new", 9, _SPELLINGS[spelling])
    assert _unread(case, "default") == []  # the scalar lane has not read it yet
    _scalar(case, "default", "new", 9)

    assert _unread(case, "default") == ["new"]
    assert _dirty(case) == ["default"]


def test_a_run_given_a_blank_namespace(case: SimpleNamespace) -> None:
    _turn(case, "blank", 1, "")
    _scalar(case, "", "blank", 1)

    claim = _count(case, "", "blank", 1)

    assert _unread(case, "") == []
    assert _dirty(case) == []
    # Every fenced write must find the claim under the same key.
    claim = case.adapter.claim_counting_namespace("", run_id="run-1", lease_seconds=600, now=_AT)
    fence = {"run_id": "run-1", "incarnation": claim["incarnation"], "epoch": claim["epoch"]}
    assert case.adapter.record_count_decisions("", [], perceiver_version="v1", **fence)["fence_ok"]
    case.adapter.retire_prior_version_occurrences("", ["blank"], perceiver_version="v1", **fence)
    # Raises when the claim is not found.
    assert case.adapter.retire_overlapping_version_occurrences("", [("a", "b")], **fence) == []
    for create_only in (True, False):
        case.adapter.mark_counting_flag_state("", enabled=True, at=_AT, create_only=create_only)
    assert len(case.adapter.counting_flag_sweep_targets(
        enabled=False, namespaces=[""], limit=10
    )) == 1


@pytest.mark.parametrize("name", [" ", "\t", "\n", "\r", "\v", "\f", " a", "a ", "a\t"])
def test_a_name_with_a_space_at_either_end(case: SimpleNamespace, name: str) -> None:
    _turn(case, "older", 1, None)
    _turn(case, "padded", 5, name)
    _scalar(case, "default", "older", 1)
    _scalar(case, name, "padded", 5)
    case.store.execute(
        "CREATE (:TypedAssertionHead {source_key: 'k'})-[:CURRENT]->(:TypedAssertion "
        "{assertion_key: 'k', assertion_id: 'k', namespace: $ns, claim_ordinal: 1, "
        "operation: 'occurrence'})",
        params={"ns": name},
    )

    if case.engine == "neo4j":
        assert sorted(_dirty(case)) == sorted(["default", name])
        _count(case, name, "padded", 5)
        assert _unread(case, name) == []
        assert case.adapter.counting_flag_sweep_targets(
            enabled=False, namespaces=[name], limit=10) == [name]
    else:
        # FalkorDB cannot store such a key, so counting leaves the namespace alone.
        assert _dirty(case) == ["default"]
        assert _unread(case, name) == []
        assert case.adapter.claim_counting_namespace(
            name, run_id="run-1", lease_seconds=600, now=_AT) is None
        case.adapter.mark_counting_flag_state(name, enabled=True, at=_AT)
        assert case.adapter.counting_flag_sweep_targets(
            enabled=False, namespaces=None, limit=10) == []
        assert _marks(case) == []

    assert _unread(case, "default") == ["older"]  # its place did not move
    _count(case, "default", "older", 1)
    assert _unread(case, "default") == []


@pytest.mark.parametrize("path", PATHS)
def test_an_erase_resets_every_cursor_of_the_default_namespace(
    case: SimpleNamespace, path: str
) -> None:
    _create_subject_entity(case, "default")
    for minute, (name, stored) in enumerate(_SPELLINGS.items(), start=1):
        _turn(case, name, minute, stored)
    _record_assertion(
        case, namespace="default", anchor="named", value=37, valid_at=_AT,
        stated_span="I went to the gym",
    )
    _turn(case, "other", 1, case.keep_ns)
    _scalar(case, "default", "none", 3)
    _count(case, "default", "none", 3)
    _count(case, case.keep_ns, "other", 1)
    case.store.execute(
        "MATCH (w:CountingConsolidationWatermark {group_id: 'default'}) "
        "SET w.rebuild_subjects = ['still-owed']"
    )

    if path == "memory":
        result = case.adapter.delete_memory_detailed("named", scope_namespace="default")
        assert result["touched"] is True
    elif path == "namespace":
        case.adapter.delete_namespace("", namespace="default")
    else:
        assert case.adapter.purge_turn_evidence("default") == 3

    assert _marks(case, "ScalarConsolidationWatermark") == []
    if path == "memory":
        # Only the owed list is carried over, with no place in the messages.
        assert _marks(case) == sorted(["default", case.keep_ns])
        assert case.adapter.list_counting_owed_namespaces(limit=10) == ["default"]
        _scalar(case, "default", "none", 3)
        assert _unread(case, "default") == ["blank", "none"]
    else:
        assert _marks(case) == [case.keep_ns]
