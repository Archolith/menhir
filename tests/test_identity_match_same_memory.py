"""``same_memory_match``: score two mentions from one memory only on a shared name spelling.

Pure (no graph, no LLM). Two people listed in the same memory often share a role ("my brothers
Derwin and Marlow") or an overlapping summary, so neither of those alone may pair them; a numbered
label ("Student 1" / "Student 2") is not one spelling either.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.identity_match import (
    BAND_LOW,
    CONTEXT_OVERLAP,
    NAME_ALIAS,
    NAME_EXACT,
    NAME_NEAR,
    RELATION_AGREE,
    RELATION_CONFLICT,
    same_memory_match,
    score_identity_match,
)
from menhir.infrastructure import mention_surfaces
from menhir.infrastructure.mention_surfaces import SurfaceRecorder, parse_surface_match

pytestmark = pytest.mark.unit

ROLE_SUMMARY = "{} is my brother"
QUARRY_SUMMARY = "{} hauls slate out of the Ferngate quarry with a blue helmet"


def _relatives(name: str) -> str:
    """A summary that states the one role every name in this module's role tests shares."""
    return ROLE_SUMMARY.format(name)


def _quarry(name: str) -> str:
    """A summary whose wording is identical for every name, so only the name separates two."""
    return QUARRY_SUMMARY.format(name)


def test_near_name_is_returned() -> None:
    result = same_memory_match(
        left_name="Derwin", left_summary="", right_name="Derwon", right_summary=""
    )
    assert result is not None
    assert result.reasons[0] == NAME_NEAR


def test_alias_name_is_returned() -> None:
    result = same_memory_match(
        left_name="Derwin", left_summary="", right_name="Derwin Vosk", right_summary=""
    )
    assert result is not None
    assert result.reasons[0] == NAME_ALIAS


def test_exact_name_with_a_relation_conflict_is_still_returned() -> None:
    result = same_memory_match(
        left_name="Derwin",
        left_summary="Derwin is my brother",
        right_name="Derwin",
        right_summary="Derwin is my father",
    )
    assert result is not None
    assert result.band == BAND_LOW
    assert result.reasons[:2] == (NAME_EXACT, RELATION_CONFLICT)


def test_different_names_with_the_same_role_return_none() -> None:
    # The scorer does see the shared role; the different names are what stop the pair.
    scored = score_identity_match(
        extracted_name="Derwin",
        extracted_summary=_relatives("Derwin"),
        candidate_name="Marlow",
        candidate_surfaces=(),
        candidate_summary=_relatives("Marlow"),
    )
    assert RELATION_AGREE in scored.reasons
    assert same_memory_match(
        left_name="Derwin",
        left_summary=_relatives("Derwin"),
        right_name="Marlow",
        right_summary=_relatives("Marlow"),
    ) is None


def test_different_names_with_overlapping_summaries_return_none() -> None:
    # The scorer does see the shared context; the different names are what stop the pair.
    scored = score_identity_match(
        extracted_name="Quentin",
        extracted_summary=_quarry("Quentin"),
        candidate_name="Bertram",
        candidate_surfaces=(),
        candidate_summary=_quarry("Bertram"),
    )
    assert CONTEXT_OVERLAP in scored.reasons
    assert same_memory_match(
        left_name="Quentin",
        left_summary=_quarry("Quentin"),
        right_name="Bertram",
        right_summary=_quarry("Bertram"),
    ) is None


def test_numbered_names_with_different_digits_return_none() -> None:
    # One character apart, so the near class would pair them without the digit rule.
    scored = score_identity_match(
        extracted_name="Student 1",
        extracted_summary="",
        candidate_name="Student 2",
        candidate_surfaces=(),
        candidate_summary="",
    )
    assert scored.reasons[0] == NAME_NEAR
    assert same_memory_match(
        left_name="Student 1", left_summary="", right_name="Student 2", right_summary=""
    ) is None


def test_numbered_names_with_the_same_digits_and_a_near_spelling_are_returned() -> None:
    result = same_memory_match(
        left_name="Student 1", left_summary="", right_name="Students 1", right_summary=""
    )
    assert result is not None
    assert result.reasons[0] == NAME_NEAR


@pytest.mark.parametrize(
    ("left_name", "right_name", "expected"),
    [
        ("Derwin", "Derwon", NAME_NEAR),
        ("Derwin Vosk", "Derwin", NAME_ALIAS),
    ],
)
def test_argument_order_gives_the_same_name_class(
    left_name: str, right_name: str, expected: str
) -> None:
    forward = same_memory_match(
        left_name=left_name, left_summary="", right_name=right_name, right_summary=""
    )
    backward = same_memory_match(
        left_name=right_name, left_summary="", right_name=left_name, right_summary=""
    )
    assert forward is not None and backward is not None
    assert forward.reasons[0] == expected
    assert backward.reasons[0] == expected


# ---------------------------------------------------------------------------
# Recorder level: same-memory merge suggestions written on the mention surfaces
# ---------------------------------------------------------------------------

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _mention(
    name: str, uuid: str, *, summary: str = "", labels: list[str] | None = None
) -> Any:
    """An extracted-node fake (name, uuid, labels, summary) for the surface recorder."""
    return SimpleNamespace(
        name=name, uuid=uuid, summary=summary, labels=labels or ["Entity", "Person"]
    )


def _canonical(kind: str, name: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    payload.update(extra)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _record_new(
    recorder: SurfaceRecorder,
    name: str,
    uuid: str,
    *,
    summary: str = "",
    labels: list[str] | None = None,
) -> None:
    """Record a mention kept as a NEW entity: its own uuid is the resolved uuid."""
    recorder.record(_mention(name, uuid, summary=summary, labels=labels), uuid)


def _record_stored(
    recorder: SurfaceRecorder, name: str, resolved_uuid: str, *, summary: str = ""
) -> None:
    """Record a mention merged into a stored entity: its own uuid differs from the resolved one."""
    recorder.record(_mention(name, f"ext-{name}-{resolved_uuid}", summary=summary), resolved_uuid)


def _proposal_of(surface: str) -> str | None:
    return parse_surface_match(surface)[2]


def test_two_new_near_names_pair_the_later_into_the_earlier() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_new(recorder, "Veldon", "new-2")

    surfaces = recorder.surfaces_by_uuid()
    assert surfaces["new-1"] == [_canonical("person", "Velden")]
    assert len(surfaces["new-2"]) == 1
    band, reasons, proposed = parse_surface_match(surfaces["new-2"][0])
    assert (band, proposed) == (None, "new-1")
    assert reasons[0] == NAME_NEAR
    assert "b" not in json.loads(surfaces["new-2"][0])


def test_first_name_star_does_not_pair_the_two_other_new_names() -> None:
    assert same_memory_match(
        left_name="Veldon", left_summary="", right_name="First Velden", right_summary=""
    ) is None
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-a")
    _record_new(recorder, "Veldon", "new-b")
    _record_new(recorder, "First Velden", "new-c")

    surfaces = recorder.surfaces_by_uuid()
    assert surfaces["new-a"] == [_canonical("person", "Velden")]
    assert len(surfaces["new-b"]) == 1 and _proposal_of(surfaces["new-b"][0]) == "new-a"
    assert len(surfaces["new-c"]) == 1 and _proposal_of(surfaces["new-c"][0]) == "new-a"


@pytest.mark.parametrize("new_first", [True, False], ids=["new-first", "stored-first"])
def test_new_name_proposes_into_a_stored_entity_in_either_order(new_first: bool) -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    if new_first:
        _record_new(recorder, "Velden", "new-1")
        _record_stored(recorder, "Veldon", "stored-1")
    else:
        _record_stored(recorder, "Veldon", "stored-1")
        _record_new(recorder, "Velden", "new-1")

    surfaces = recorder.surfaces_by_uuid()
    assert _proposal_of(surfaces["new-1"][0]) == "stored-1"
    assert surfaces["stored-1"] == [_canonical("person", "Veldon")]


def test_two_stored_entities_are_not_suggested() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_stored(recorder, "Velden", "stored-1")
    _record_stored(recorder, "Veldon", "stored-2")

    assert recorder.surfaces_by_uuid() == {
        "stored-1": [_canonical("person", "Velden")],
        "stored-2": [_canonical("person", "Veldon")],
    }


def test_carrier_with_an_existing_proposal_keeps_both_suggestions() -> None:
    def lookup(node: Any, resolved_uuid: str) -> dict[str, Any] | None:
        if getattr(node, "uuid", None) == resolved_uuid == "new-1":
            return {"b": "low", "c": [NAME_NEAR, "relation_unknown"], "p": "stored-1"}
        return None

    recorder = SurfaceRecorder(match_lookup=lookup, suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_stored(recorder, "Veldon", "stored-1")
    _record_stored(recorder, "Veldenn", "stored-2")

    surfaces = recorder.surfaces_by_uuid()
    assert surfaces["new-1"] == [
        _canonical(
            "person", "Velden", b="low", c=[NAME_NEAR, "relation_unknown"], p="stored-1"
        ),
        _canonical("person", "Velden", c=[NAME_NEAR, "relation_unknown"], p="stored-2"),
    ]
    assert surfaces["stored-1"] == [_canonical("person", "Veldon")]
    assert surfaces["stored-2"] == [_canonical("person", "Veldenn")]


def test_one_new_name_near_two_stored_names_keeps_both_suggestions() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_stored(recorder, "Veldon", "stored-1")
    _record_stored(recorder, "Veldenn", "stored-2")
    _record_new(recorder, "Velden", "new-1")

    reasons = [NAME_NEAR, "relation_unknown"]
    surfaces = recorder.surfaces_by_uuid()
    assert surfaces["new-1"] == [
        _canonical("person", "Velden", c=reasons, p="stored-1"),
        _canonical("person", "Velden", c=reasons, p="stored-2"),
    ]
    assert surfaces["stored-1"] == [_canonical("person", "Veldon")]
    assert surfaces["stored-2"] == [_canonical("person", "Veldenn")]


def test_pair_already_proposed_is_not_duplicated() -> None:
    def lookup(node: Any, resolved_uuid: str) -> dict[str, Any] | None:
        if getattr(node, "uuid", None) == resolved_uuid == "new-1":
            return {"p": "stored-1"}
        return None

    recorder = SurfaceRecorder(match_lookup=lookup, suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_stored(recorder, "Veldon", "stored-1")

    assert recorder.surfaces_by_uuid() == {
        "new-1": [_canonical("person", "Velden", p="stored-1")],
        "stored-1": [_canonical("person", "Veldon")],
    }


def test_two_extracted_names_resolving_to_one_uuid_are_not_paired() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_new(recorder, "Veldon", "new-1")

    assert recorder.surfaces_by_uuid() == {
        "new-1": [_canonical("person", "Velden"), _canonical("person", "Veldon")]
    }


def test_non_person_kinds_and_self_marker_names_are_not_remembered() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "org-1", labels=["Entity", "Organization"])
    _record_new(recorder, "Veldon", "new-1")
    _record_new(recorder, "MenhirCurrentSpeaker_abc", "marker-1")
    _record_new(recorder, "MenhirCurrentSpeaker_abd", "marker-2")

    assert recorder.surfaces_by_uuid() == {
        "org-1": [_canonical("organization", "Velden")],
        "new-1": [_canonical("person", "Veldon")],
    }


def test_same_role_with_different_names_is_not_paired() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Derwin", "new-1", summary="Derwin is my brother")
    _record_new(recorder, "Marlow", "new-2", summary="Marlow is my brother")

    assert recorder.surfaces_by_uuid() == {
        "new-1": [_canonical("person", "Derwin", r="brother")],
        "new-2": [_canonical("person", "Marlow", r="brother")],
    }


def test_flag_off_by_default_is_byte_identical() -> None:
    expected = {
        "new-1": [_canonical("person", "Velden")],
        "new-2": [_canonical("person", "Veldon")],
    }
    for recorder in (SurfaceRecorder(), SurfaceRecorder(suggest_same_memory=False)):
        _record_new(recorder, "Velden", "new-1")
        _record_new(recorder, "Veldon", "new-2")
        assert recorder.surfaces_by_uuid() == expected


def test_surfaces_by_uuid_twice_gives_the_same_answer() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_new(recorder, "Veldon", "new-2")

    first = recorder.surfaces_by_uuid()
    second = recorder.surfaces_by_uuid()
    assert first == second
    assert _proposal_of(first["new-2"][0]) == "new-1"


def test_failing_comparison_returns_surfaces_without_suggestions(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _fail(*, left_name: str, left_summary: str, right_name: str, right_summary: str) -> None:
        raise RuntimeError(f"cannot compare {left_name} with {right_name}")

    monkeypatch.setattr(mention_surfaces, "same_memory_match", _fail)
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "new-1")
    _record_new(recorder, "Veldon", "new-2")

    with caplog.at_level(logging.WARNING):
        surfaces = recorder.surfaces_by_uuid()
    assert surfaces == {
        "new-1": [_canonical("person", "Velden")],
        "new-2": [_canonical("person", "Veldon")],
    }
    assert "Velden" not in caplog.text and "Veldon" not in caplog.text
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_comparison_stops_after_the_first_64_people() -> None:
    recorder = SurfaceRecorder(suggest_same_memory=True)
    _record_new(recorder, "Velden", "p-00")
    _record_new(recorder, "Veldon", "p-01")
    for index in range(2, 64):
        _record_new(recorder, f"Quarry{index:02d}worker", f"p-{index:02d}")
    _record_new(recorder, "Alfa", "p-64")
    _record_new(recorder, "Alfaa", "p-65")

    surfaces = recorder.surfaces_by_uuid()
    assert _proposal_of(surfaces["p-01"][0]) == "p-00"
    assert surfaces["p-64"] == [_canonical("person", "Alfa")]
    assert surfaces["p-65"] == [_canonical("person", "Alfaa")]


# ---------------------------------------------------------------------------
# End to end through GraphitiClient.add_episode (fake native, fake fence tx)
# ---------------------------------------------------------------------------


class _ForkNative:
    """Fake native add_episode that reports each extracted node's resolution on the trace."""

    def __init__(self) -> None:
        self.driver = SimpleNamespace()
        self.kwargs: dict[str, Any] = {}
        self.resolutions: list[tuple[Any, str]] = []

    async def add_episode(
        self,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        group_id: str = "",
        new_episode_uuid: str | None = None,
        publish_fence: Any = None,
        entity_types: Any = None,
        resolution_trace: Any = None,
        **_kwargs: Any,
    ) -> Any:
        self.kwargs = {"resolution_trace": resolution_trace, "publish_fence": publish_fence}
        if resolution_trace is not None:
            for extracted, resolved in self.resolutions:
                resolution_trace.record_node_resolution(extracted, resolved)
        return SimpleNamespace(episode=SimpleNamespace(uuid="ep-1"), edges=[])


class _EmptyEvidenceBackend:
    """A ``GraphBackend``-shaped fake that reports no stored identity evidence."""

    def fetch_identity_evidence(self, *, node_uuid: str, namespace: str) -> list[str]:
        return []


async def _drive_client(
    native: _ForkNative,
    *,
    mode: str,
    resolutions: list[tuple[Any, str]],
    fence: Any,
) -> Any:
    from menhir.infrastructure.graphiti_client import GraphitiClient

    native.resolutions = resolutions
    client = GraphitiClient(
        client=native,
        identity_match_mode=mode,
        entity_types_mode="on",
        entity_mention_surfaces_mode="on",
        graph_backend=_EmptyEvidenceBackend(),
    )
    return await client.add_episode(
        name="t",
        episode_body="x",
        source_description="u",
        reference_time=NOW,
        group_id="g",
        new_episode_uuid="twin",
        publish_fence=fence,
    )


async def _surface_writes(fence: Any) -> dict[str, list[str]]:
    class _Tx:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def execute(self, query: str, params: dict[str, Any] | None = None) -> list[Any]:
            self.calls.append((query, dict(params or {})))
            return []

    tx = _Tx()
    await fence.after_write_extras[-1](tx, episode_uuid="ep-1", entity_edge_uuids=[])
    # One statement carries every entity, as `rows`.
    return {
        row["uuid"]: row["surfaces"]
        for query, params in tx.calls
        if "m.surfaces" in query
        for row in params["rows"]
    }


def _publish_fence() -> Any:
    from menhir.infrastructure.publish_fence import (
        ClaimFence,
        GateFence,
        MenhirPublishFence,
    )

    return MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))


async def test_end_to_end_two_new_near_names_get_a_suggestion() -> None:
    native = _ForkNative()
    await _drive_client(
        native,
        mode="on",
        resolutions=[
            (_mention("Velden", "new-1"), "new-1"),
            (_mention("Veldon", "new-2"), "new-2"),
        ],
        fence=_publish_fence(),
    )
    writes = await _surface_writes(native.kwargs["publish_fence"])
    assert writes["new-1"] == [_canonical("person", "Velden")]
    band, reasons, proposed = parse_surface_match(writes["new-2"][0])
    assert (band, proposed) == (None, "new-1")
    assert reasons[0] == NAME_NEAR


async def test_end_to_end_flag_off_is_byte_identical() -> None:
    native = _ForkNative()
    await _drive_client(
        native,
        mode="off",
        resolutions=[
            (_mention("Velden", "new-1"), "new-1"),
            (_mention("Veldon", "new-2"), "new-2"),
        ],
        fence=_publish_fence(),
    )
    writes = await _surface_writes(native.kwargs["publish_fence"])
    assert writes == {
        "new-1": [_canonical("person", "Velden")],
        "new-2": [_canonical("person", "Veldon")],
    }
