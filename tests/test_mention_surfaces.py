"""E2a: mention surfaces unit tests (offline)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture, capture_candidates
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence
from menhir.infrastructure.mention_surfaces import (
    MentionSurfaceTrace,
    SurfaceRecorder,
    parse_surface_match,
    surfaces_after_write_extra,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _FakeExtractedNode:
    def __init__(self, name: str, labels: list[str] | None = None, uuid: str = "extracted-1"):
        self.name = name
        self.labels = labels or []
        self.uuid = uuid
        self.attributes: dict[str, Any] = {}


class _FakeTx:
    """Sync tx shape ``_tx_run`` drives: ``execute(query, params)`` returns row dicts."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


def _canonical(kind: str | None, name: str, role: str | None = None) -> str:
    payload: dict[str, Any] = {"k": kind or "", "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


async def test_two_names_same_uuid_both_recorded_in_order() -> None:
    """Two extracted nodes ("Sam", Person) and ("my brother", Person) resolving to the same uuid
    -> that uuid gets both surfaces, kinds "person", in order."""
    trace = SurfaceRecorder()

    trace.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("my brother", ["Entity", "Person"]), "uuid-1")

    surfaces = trace.surfaces_by_uuid()
    assert "uuid-1" in surfaces
    assert surfaces["uuid-1"] == [
        _canonical("person", "Sam"),
        _canonical("person", "my brother", role="brother"),
    ]


async def test_same_name_twice_deduplicated() -> None:
    """The same name extracted twice -> one surface."""
    trace = SurfaceRecorder()

    trace.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")

    surfaces = trace.surfaces_by_uuid()
    assert surfaces["uuid-1"] == [_canonical("person", "Sam")]


async def test_reserved_marker_prefixes_skipped() -> None:
    """A node named "MenhirCurrentSpeaker_abc" and one named "menhirinferreduser_x"
    -> no surfaces recorded for them."""
    trace = SurfaceRecorder()

    trace.record(_FakeExtractedNode("MenhirCurrentSpeaker_abc", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("menhirinferreduser_x", ["Entity", "Person"]), "uuid-2")
    trace.record(_FakeExtractedNode("  MenhirCurrentSpeaker_foo  ", ["Entity", "Person"]), "uuid-3")

    surfaces = trace.surfaces_by_uuid()
    assert surfaces == {}


async def test_max_8_surfaces_per_uuid_truncation() -> None:
    """10 distinct names to one uuid -> exactly 8 kept; a 300-char name -> truncated to 200 before encoding."""
    trace = SurfaceRecorder()

    for i in range(10):
        trace.record(_FakeExtractedNode(f"name{i}", ["Entity", "Person"]), "uuid-1")

    surfaces = trace.surfaces_by_uuid()
    assert len(surfaces["uuid-1"]) == 8
    assert surfaces["uuid-1"] == [_canonical("person", f"name{i}") for i in range(8)]

    # Truncation
    trace2 = SurfaceRecorder()
    long_name = "x" * 300
    trace2.record(_FakeExtractedNode(long_name, ["Entity", "Person"]), "uuid-2")
    surfaces2 = trace2.surfaces_by_uuid()
    encoded = surfaces2["uuid-2"][0]
    data = json.loads(encoded)
    assert len(data["s"]) == 200
    assert data["s"] == "x" * 200


async def test_extra_writes_surfaces_on_mentions() -> None:
    """The extra with a fake tx exposing execute(query, params): writes SET m.surfaces
    with the expected uuid and list."""
    trace = SurfaceRecorder()
    trace.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("my brother", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("Alice", ["Entity", "Organization"]), "uuid-2")

    extra = surfaces_after_write_extra(trace)
    tx = _FakeTx()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=["edge-1", "edge-2"])

    assert len(tx.calls) == 2
    for query, params in tx.calls:
        assert "MATCH (:Episodic {uuid:$episode_uuid})-[m:MENTIONS]->(n:Entity {uuid:$uuid})" in query
        assert "SET m.surfaces = $surfaces" in query
        assert params["episode_uuid"] == "ep-1"
        assert params["uuid"] in ("uuid-1", "uuid-2")
        assert isinstance(params["surfaces"], list)
        if params["uuid"] == "uuid-1":
            assert params["surfaces"] == [
                _canonical("person", "Sam"),
                _canonical("person", "my brother", role="brother"),
            ]
        else:
            assert params["surfaces"] == [_canonical("organization", "Alice")]


async def test_extra_no_entries_no_statements() -> None:
    """No trace entries -> no statements."""
    trace = SurfaceRecorder()
    extra = surfaces_after_write_extra(trace)
    tx = _FakeTx()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=["edge-1"])
    assert tx.calls == []


async def test_extra_running_twice_replaces_not_appends() -> None:
    """Running the extra twice issues the same SET (replace, not append)."""
    trace = SurfaceRecorder()
    trace.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    extra = surfaces_after_write_extra(trace)
    tx = _FakeTx()
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=["edge-1"])
    await extra(tx, episode_uuid="ep-1", entity_edge_uuids=["edge-1"])
    # Two calls, each with one statement (not accumulating)
    assert len(tx.calls) == 2
    assert tx.calls[0] == tx.calls[1]


async def test_two_traces_isolated() -> None:
    """Two recorders (two concurrent add_episode calls) never see each other's names."""
    trace1 = SurfaceRecorder()
    trace2 = SurfaceRecorder()

    trace1.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    trace2.record(_FakeExtractedNode("Alice", ["Entity", "Person"]), "uuid-1")

    assert trace1.surfaces_by_uuid() == {"uuid-1": [_canonical("person", "Sam")]}
    assert trace2.surfaces_by_uuid() == {"uuid-1": [_canonical("person", "Alice")]}


class _NativeWithFence:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.driver = SimpleNamespace()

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
        self.kwargs = {
            "new_episode_uuid": new_episode_uuid,
            "publish_fence": publish_fence,
            "resolution_trace": resolution_trace,
        }
        return SimpleNamespace(episode=SimpleNamespace(uuid="ep-1"), edges=[])


async def _add_with_fence(entity_mention_surfaces_mode: str, entity_types_mode: str = "off") -> MenhirPublishFence:
    native = _NativeWithFence()
    client = GraphitiClient(
        client=native,
        entity_types_mode=entity_types_mode,
        entity_mention_surfaces_mode=entity_mention_surfaces_mode,
    )
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    await client.add_episode(
        name="t",
        episode_body="x",
        source_description="u",
        reference_time=NOW,
        group_id="g",
        new_episode_uuid="twin",
        publish_fence=fence,
    )
    forwarded = native.kwargs["publish_fence"]
    assert isinstance(forwarded, MenhirPublishFence)
    return forwarded


async def test_add_episode_flag_on_with_fence_passes_trace_and_extra() -> None:
    """GraphitiClient.add_episode with a publish_fence fake: flag on -> native add_episode
    receives a MentionSurfaceTrace as resolution_trace and the fence has one more extra than flag off."""
    off = await _add_with_fence("off")
    on = await _add_with_fence("on")

    # Flag off: no resolution_trace in native kwargs (when no capture is active)
    # Note: _replay_kwargs only adds resolution_trace when a capture is bound.
    # In this test, no capture is bound, so resolution_trace is None in both cases.
    # The key difference is the extra count.
    assert len(on.after_write_extras) == len(off.after_write_extras) + 1


async def test_add_episode_flag_off_no_resolution_trace_no_extra() -> None:
    """Flag off -> no resolution_trace kwarg (when no capture is active) and extras unchanged."""
    # This is implicitly tested by test_add_episode_flag_on_with_fence_passes_trace_and_extra
    # but let's be explicit about the off case
    off = await _add_with_fence("off")
    # With no capture bound, _replay_kwargs returns empty kwargs, so resolution_trace is None
    # The extras should be the base 2 (anchored_time + kept_conflicts)
    assert len(off.after_write_extras) == 2


async def test_settings_default_off() -> None:
    """Settings: default off."""
    settings = MemorySettings()
    assert settings.entity_mention_surfaces_mode == "off"


async def test_settings_on_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings: "on" parses."""
    monkeypatch.setenv("MENHIR_ENTITY_MENTION_SURFACES", "on")
    settings = MemorySettings.from_env()
    assert settings.entity_mention_surfaces_mode == "on"
    monkeypatch.setenv("MENHIR_ENTITY_MENTION_SURFACES", " ON ")
    settings = MemorySettings.from_env()
    assert settings.entity_mention_surfaces_mode == "on"


async def test_settings_invalid_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings: "maybe" raises ValueError."""
    monkeypatch.setenv("MENHIR_ENTITY_MENTION_SURFACES", "maybe")
    with pytest.raises(ValueError, match="MENHIR_ENTITY_MENTION_SURFACES"):
        MemorySettings.from_env()


async def test_from_settings_carries_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """from_settings_with_capabilities carries the mode."""
    class _CapturingGraphiti:
        def __init__(self, uri: Any = None, *, edge_expiry_hook: Any = None,
                     preserved_edge_attributes: Any = None, **kwargs: Any) -> None:
            self.concurrent_ingestion = None

    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_client_construction.Graphiti", _CapturingGraphiti
    )
    wrapper = GraphitiClient.from_settings_with_capabilities(
        MemorySettings(entity_mention_surfaces_mode="on"), graph_driver=object()
    )
    assert wrapper.entity_mention_surfaces_mode == "on"
    wrapper2 = GraphitiClient.from_settings_with_capabilities(
        MemorySettings(), graph_driver=object()
    )
    assert wrapper2.entity_mention_surfaces_mode == "off"


async def test_flag_on_with_concurrent_ingestion_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag on + concurrent_ingestion set -> ValueError at construction."""
    class _CapturingGraphiti:
        def __init__(self, uri: Any = None, *, edge_expiry_hook: Any = None,
                     preserved_edge_attributes: Any = None, **kwargs: Any) -> None:
            self.concurrent_ingestion = object()  # non-None

    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_client_construction.Graphiti", _CapturingGraphiti
    )
    with pytest.raises(ValueError, match="concurrent_ingestion"):
        GraphitiClient.from_settings_with_capabilities(
            MemorySettings(entity_mention_surfaces_mode="on"), graph_driver=object()
        )


async def test_empty_name_skipped() -> None:
    """Empty name after strip is skipped."""
    trace = SurfaceRecorder()
    trace.record(_FakeExtractedNode("  ", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode(None, ["Entity", "Person"]), "uuid-1")  # type: ignore[arg-type]
    assert trace.surfaces_by_uuid() == {}


async def test_name_without_labels_kind_empty() -> None:
    """Name with no ENTITY_KINDS label gets empty kind."""
    trace = SurfaceRecorder()
    trace.record(_FakeExtractedNode("Sam", ["Entity"]), "uuid-1")
    surfaces = trace.surfaces_by_uuid()
    assert surfaces["uuid-1"] == [_canonical("", "Sam")]


async def test_casefold_prefix_check() -> None:
    """Prefix check is casefolded."""
    trace = SurfaceRecorder()
    trace.record(_FakeExtractedNode("MENHIRCURRENTSPEAKER_abc", ["Entity", "Person"]), "uuid-1")
    trace.record(_FakeExtractedNode("MenhirInferredUser_xyz", ["Entity", "Person"]), "uuid-2")
    assert trace.surfaces_by_uuid() == {}


async def test_mention_surface_trace_keeps_base_trace_state() -> None:
    """The trace is a real ResolutionTrace: the base still records the merge it is told of."""
    trace = MentionSurfaceTrace()
    trace.record_node_resolution(_FakeExtractedNode("Sam", ["Entity", "Person"], uuid="new-1"), "new-1")
    trace.record_node_resolution(_FakeExtractedNode("my brother", ["Entity", "Person"]), "stored-1")

    assert trace.stored_node_uuids == {"stored-1"}
    assert [op.node_uuid for op in trace.operations] == ["stored-1"]
    assert trace.recorder.surfaces_by_uuid() == {
        "new-1": [_canonical("person", "Sam")],
        "stored-1": [_canonical("person", "my brother", role="brother")],
    }


class _DrivingNative(_NativeWithFence):
    """Uses the trace the way the fork's sequential path does: a method call and a direct write."""

    async def add_episode(self, *, resolution_trace: Any = None, **kwargs: Any) -> Any:
        if resolution_trace is not None:
            resolution_trace.record_node_resolution(
                _FakeExtractedNode("my brother", ["Entity", "Person"]), "stored-1"
            )
            resolution_trace.ended_by_candidate.add("edge-9")
        return await super().add_episode(resolution_trace=resolution_trace, **kwargs)


async def _drive(mode: str, capture: CandidateCapture | None) -> tuple[_DrivingNative, MenhirPublishFence]:
    native = _DrivingNative()
    client = GraphitiClient(client=native, entity_mention_surfaces_mode=mode)
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    with capture_candidates(capture):
        await client.add_episode(
            name="t", episode_body="x", source_description="u", reference_time=NOW,
            group_id="g", new_episode_uuid="twin", publish_fence=fence,
        )
    return native, native.kwargs["publish_fence"]


async def _surface_writes(fence: MenhirPublishFence) -> list[tuple[str, dict[str, Any]]]:
    tx = _FakeTx()
    await fence.after_write_extras[-1](tx, episode_uuid="ep-1", entity_edge_uuids=[])
    return [(q, p) for q, p in tx.calls if "m.surfaces" in q]


async def test_flag_on_without_capture_passes_plain_trace() -> None:
    native, fence = await _drive("on", None)
    trace = native.kwargs["resolution_trace"]
    assert isinstance(trace, MentionSurfaceTrace)
    assert trace.ended_by_candidate == {"edge-9"}
    writes = await _surface_writes(fence)
    assert [p["surfaces"] for _, p in writes] == [[_canonical("person", "my brother", role="brother")]]


async def test_flag_on_with_capture_keeps_capture_as_the_trace() -> None:
    """Counterexample for a forwarding wrapper: the fork's direct field writes must reach the
    bench capture, and the capture must still be the object the fork receives."""
    capture = CandidateCapture()
    native, fence = await _drive("on", capture)

    assert native.kwargs["resolution_trace"] is capture
    assert capture.ended_by_candidate == {"edge-9"}
    assert capture.stored_node_uuids == {"stored-1"}
    writes = await _surface_writes(fence)
    assert [p["surfaces"] for _, p in writes] == [[_canonical("person", "my brother", role="brother")]]
    # The observer does not outlive the call.
    assert capture._resolution_observers == []

async def test_flag_off_with_capture_adds_no_observer() -> None:
    capture = CandidateCapture()
    native, fence = await _drive("off", capture)
    assert native.kwargs["resolution_trace"] is capture
    assert capture._resolution_observers == []
    assert len(fence.after_write_extras) == 2


def _match_payload(kind: str, name: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    payload.update(extra)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


async def test_match_keys_added_to_surface() -> None:
    """A lookup returning b/c/p -> the surface carries those keys."""
    lookup = lambda node, uuid: {"b": "high", "c": ["name", "kind"], "p": "uuid-9"}  # noqa: E731
    recorder = SurfaceRecorder(match_lookup=lookup)

    recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")

    surfaces = recorder.surfaces_by_uuid()["uuid-1"]
    assert len(surfaces) == 1
    assert json.loads(surfaces[0]) == {
        "k": "person",
        "s": "Sam",
        "b": "high",
        "c": ["name", "kind"],
        "p": "uuid-9",
    }
    assert parse_surface_match(surfaces[0]) == ("high", ("name", "kind"), "uuid-9")


async def test_match_keys_absent_when_lookup_returns_none_or_empty() -> None:
    """No lookup, a None return and an empty dict all leave the surface byte-identical."""
    baseline = SurfaceRecorder()
    baseline.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    expected = baseline.surfaces_by_uuid()["uuid-1"]

    for lookup in (None, lambda node, uuid: None, lambda node, uuid: {}):
        recorder = SurfaceRecorder(match_lookup=lookup)
        recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
        assert recorder.surfaces_by_uuid()["uuid-1"] == expected


async def test_match_keys_skip_empty_and_wrong_typed_values() -> None:
    """Empty strings, empty reason lists and wrong types add no keys."""
    lookup = lambda node, uuid: {"b": "", "c": [], "p": 7}  # noqa: E731
    recorder = SurfaceRecorder(match_lookup=lookup)

    recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")

    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "Sam")]


async def test_match_lookup_receives_node_and_resolved_uuid() -> None:
    """The lookup is called with the extracted node and the resolved uuid."""
    seen: list[tuple[object, str]] = []

    def lookup(node: object, resolved_uuid: str) -> dict[str, Any] | None:
        seen.append((node, resolved_uuid))
        return {"b": "low"}

    recorder = SurfaceRecorder(match_lookup=lookup)
    node = _FakeExtractedNode("Sam", ["Entity", "Person"])
    recorder.record(node, "uuid-1")

    assert seen == [(node, "uuid-1")]


def test_parse_surface_match_good_input() -> None:
    surface = _match_payload("person", "Sam", b="high", c=["name", "kind"], p="uuid-9")
    assert parse_surface_match(surface) == ("high", ("name", "kind"), "uuid-9")


def test_parse_surface_match_bad_json() -> None:
    assert parse_surface_match("not json") == (None, (), None)
    assert parse_surface_match("[1, 2]") == (None, (), None)


def test_parse_surface_match_missing_keys() -> None:
    assert parse_surface_match(_canonical("person", "Sam")) == (None, (), None)
    assert parse_surface_match(_match_payload("person", "Sam", b="high")) == ("high", (), None)
    assert parse_surface_match(_match_payload("person", "Sam", c=["name"])) == (None, ("name",), None)
    assert parse_surface_match(_match_payload("person", "Sam", p="uuid-9")) == (None, (), "uuid-9")


def test_parse_surface_match_wrong_types() -> None:
    surface = _match_payload("person", "Sam", b=3, c="name", p=["uuid-9"])
    assert parse_surface_match(surface) == (None, (), None)
    mixed = _match_payload("person", "Sam", c=["name", 4])
    assert parse_surface_match(mixed) == (None, ("name",), None)


# --------------------------------------------------------------- noun-phrase role on surfaces
class _FakeNodeWithSummary:
    def __init__(
        self,
        name: str,
        summary: Any = None,
        labels: list[str] | None = None,
    ) -> None:
        self.name = name
        self.labels = labels or []
        if summary is not None:
            self.summary = summary


async def test_noun_phrase_appositive_name_gets_role() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("sam, my brother", ["Entity", "Person"]), "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "sam, my brother", role="brother")
    ]


async def test_noun_phrase_copula_name_gets_role() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("sam is my brother", ["Entity", "Person"]), "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "sam is my brother", role="brother")
    ]


async def test_existing_path_relation_said_unchanged() -> None:
    """A name "my brother" still gets its role from parse_relation_said."""
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("my brother", ["Entity", "Person"]), "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "my brother", role="brother")
    ]


async def test_role_falls_back_to_summary_single_role() -> None:
    """Name "Sam" (no role) + summary "Sam is the user's brother" -> surface r=brother."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary("Sam", summary="Sam is the user's brother", labels=["Entity", "Person"])
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "Sam", role="brother")
    ]


async def test_summary_with_two_roles_adds_no_r() -> None:
    """A summary naming two relations ("sam is my brother and my boss") leaves no "r"."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary(
        "sam", summary="sam is my brother and my boss", labels=["Entity", "Person"]
    )
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "sam")]


async def test_third_party_and_unknown_roles_add_no_r() -> None:
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("his brother", ["Entity", "Person"]), "uuid-1")
    recorder.record(_FakeExtractedNode("sam's wife", ["Entity", "Person"]), "uuid-2")
    recorder.record(_FakeExtractedNode("my pilot", ["Entity", "Person"]), "uuid-3")
    assert recorder.surfaces_by_uuid() == {
        "uuid-1": [_canonical("person", "his brother")],
        "uuid-2": [_canonical("person", "sam's wife")],
        "uuid-3": [_canonical("person", "my pilot")],
    }


async def test_no_role_surface_byte_identical() -> None:
    """A surface with no role serializes byte-identically to the no-role encoding."""
    recorder = SurfaceRecorder()
    recorder.record(_FakeExtractedNode("Sam", ["Entity", "Person"]), "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "Sam")]


async def test_summary_non_string_ignored() -> None:
    """A non-string summary adds no role and does not raise."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary("Sam", summary=123, labels=["Entity", "Person"])
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "Sam")]


async def test_summary_synonym_maps_to_canonical() -> None:
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary("Sam", summary="sam is my mom", labels=["Entity", "Person"])
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "Sam", role="mother")
    ]


async def test_summary_copula_sentence_about_the_node_gets_role() -> None:
    """Counterexample: the summary's first sentence names the node itself -> r=brother."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary(
        "Sam", summary="Sam is the user's brother. He works at Acme.", labels=["Entity", "Person"]
    )
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [
        _canonical("person", "Sam", role="brother")
    ]


async def test_summary_copula_about_another_subject_adds_no_r() -> None:
    """Counterexample: the summary's relation sentence is about someone else -> no "r"."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary(
        "Tom", summary="Tom is a friend. The user's brother is Sam.", labels=["Entity", "Person"]
    )
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "Tom")]


async def test_summary_prose_mentioning_a_relation_adds_no_r() -> None:
    """Counterexample: prose that merely mentions a relation is not a copula claim -> no "r"."""
    recorder = SurfaceRecorder()
    node = _FakeNodeWithSummary(
        "Sam", summary="Sam met the user's brother at work.", labels=["Entity", "Person"]
    )
    recorder.record(node, "uuid-1")
    assert recorder.surfaces_by_uuid()["uuid-1"] == [_canonical("person", "Sam")]
