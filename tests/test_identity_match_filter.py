"""Identity match (MENHIR_IDENTITY_MATCH): candidate filter + recorder counterexamples.

Offline (fakes only, no live DB). The filter scores a person mention against a person candidate
and EXCLUDEs a low band; the recorder writes the resulting ``b``/``c``/``p`` keys on the surface.
Both halves share one per-episode ``IdentityMatchState`` bound by ``GraphitiClient.add_episode``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.graphiti_resolution_policy import MenhirCandidateFilterHook
from menhir.infrastructure.identity_match_state import (
    IdentityMatchState,
    identity_match_state,
    match_lookup_for,
)
from menhir.infrastructure.mention_surfaces import SurfaceRecorder, parse_surface_match
from graphiti_core.candidate_filter import CandidateFilterDecision

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _surface_json(name: str, role: str | None = None, kind: str = "person") -> str:
    payload: dict[str, Any] = {"k": kind, "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _person(name: str, uuid: str, summary: str = "") -> Any:
    from graphiti_core.nodes import EntityNode

    return EntityNode(
        uuid=uuid, name=name, group_id="", labels=["Entity", "Person"],
        created_at=NOW, summary=summary, attributes={},
    )


def _org(name: str, uuid: str, summary: str = "") -> Any:
    from graphiti_core.nodes import EntityNode

    return EntityNode(
        uuid=uuid, name=name, group_id="", labels=["Entity", "Organization"],
        created_at=NOW, summary=summary, attributes={},
    )


class _FakeBackend:
    """A ``GraphBackend``-shaped fake exposing only ``fetch_identity_evidence``."""

    def __init__(self, surfaces: dict[str, list[str]], *, raises: bool = False) -> None:
        self._surfaces = surfaces
        self._raises = raises
        self.calls: list[str] = []

    def fetch_identity_evidence(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        self.calls.append(node_uuid)
        if self._raises:
            raise RuntimeError("evidence backend down")
        return list(self._surfaces.get(node_uuid, []))

    def reader(self, node_uuid: str, namespace: str) -> list[str]:
        """Positional adapter matching ``IdentityMatchState.reader``."""
        return self.fetch_identity_evidence(node_uuid=node_uuid, namespace=namespace)


def _bind(state: IdentityMatchState):
    return identity_match_state.set(state)


def _reset(token: Any) -> None:
    identity_match_state.reset(token)


async def _filter(
    hook: MenhirCandidateFilterHook, extracted: Any, candidate: Any
) -> CandidateFilterDecision:
    return await hook.filter_candidate(
        SimpleNamespace(extracted_node=extracted, candidate_node=candidate)
    )


# ---------------------------------------------------------------------------
# a. near name -> EXCLUDE; recorder leaves b=low, c starts name_near, p=candidate
# ---------------------------------------------------------------------------


async def test_near_name_excludes_and_records_proposal() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("Hansen", "ext-1")
    hanson = _person("Hanson", "cand-1")
    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    token = _bind(state)
    try:
        decision = await _filter(hook, extracted, hanson)
        assert decision is CandidateFilterDecision.EXCLUDE
        assert ("ext-1", "cand-1") in state.excluded
        result = state.result_for("ext-1", "cand-1")
        assert result is not None and result.band == "low"
        assert result.reasons[0] == "name_near"

        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        # The node is kept as a new entity: resolved uuid is its own.
        recorder.record(extracted, "ext-1")
        band, reasons, proposed = parse_surface_match(recorder.surfaces_by_uuid()["ext-1"][0])
        assert band == "low"
        assert reasons[0] == "name_near"
        assert proposed == "cand-1"
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# b. recorded role brother vs extracted "my sister" -> EXCLUDE, relation_conflict
# ---------------------------------------------------------------------------


async def test_relation_conflict_excludes() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("my sister", "ext-1")
    brother = _person("Bob", "cand-1")
    state = IdentityMatchState(
        reader=lambda uuid, ns: [_surface_json("Bob", role="brother")],
        namespace="default",
    )
    token = _bind(state)
    try:
        decision = await _filter(hook, extracted, brother)
        assert decision is CandidateFilterDecision.EXCLUDE
        result = state.result_for("ext-1", "cand-1")
        assert result is not None and result.band == "low"
        assert "relation_conflict" in result.reasons
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# c. exact "Sam" vs person "Sam" -> INCLUDE; resolved to Sam -> surface b=high
# ---------------------------------------------------------------------------


async def test_exact_name_includes_and_high_band() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("Sam", "ext-1")
    sam = _person("Sam", "cand-1")
    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    token = _bind(state)
    try:
        decision = await _filter(hook, extracted, sam)
        assert decision is CandidateFilterDecision.INCLUDE
        result = state.result_for("ext-1", "cand-1")
        assert result is not None and result.band == "high"

        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "cand-1")  # resolved to Sam
        band, reasons, _ = parse_surface_match(recorder.surfaces_by_uuid()["cand-1"][0])
        assert band == "high"
        assert reasons[0] == "name_exact"
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# d. evidence reader raises -> INCLUDE; recorder b=medium, c=[evidence_unavailable]
# ---------------------------------------------------------------------------


async def test_evidence_error_includes_medium() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("Hansen", "ext-1")
    hanson = _person("Hanson", "cand-1")
    state = IdentityMatchState(
        reader=lambda uuid, ns: (_ for _ in ()).throw(RuntimeError("down")),
        namespace="default",
    )
    token = _bind(state)
    try:
        decision = await _filter(hook, extracted, hanson)
        assert decision is CandidateFilterDecision.INCLUDE
        result = state.result_for("ext-1", "cand-1")
        assert result is not None and result.band == "medium"
        assert result.reasons == ("evidence_unavailable",)

        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "cand-1")
        band, reasons, proposed = parse_surface_match(recorder.surfaces_by_uuid()["cand-1"][0])
        assert band == "medium"
        assert list(reasons) == ["evidence_unavailable"]
        assert proposed is None
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# f. non-person extracted or non-person candidate -> no read, decision unchanged
# ---------------------------------------------------------------------------


async def test_non_person_pairs_skip_the_reader() -> None:
    hook = MenhirCandidateFilterHook()
    backend = _FakeBackend({"cand-1": [_surface_json("Hanson")]})
    state = IdentityMatchState(reader=backend.reader, namespace="default")
    token = _bind(state)
    try:
        # non-person extracted
        assert await _filter(hook, _org("Hansen", "ext-1"), _person("Hanson", "cand-1")) is (
            CandidateFilterDecision.INCLUDE
        )
        # non-person candidate
        assert await _filter(hook, _person("Hansen", "ext-2"), _org("Hanson", "cand-1")) is (
            CandidateFilterDecision.INCLUDE
        )
        assert backend.calls == []
        assert state.scores == {}
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# g. structural/view/self candidates still EXCLUDE with their reason (no reader call)
# ---------------------------------------------------------------------------


async def test_existing_exclusions_unchanged_and_no_read() -> None:
    hook = MenhirCandidateFilterHook()
    backend = _FakeBackend({"c1": []})
    state = IdentityMatchState(reader=backend.reader, namespace="default")
    token = _bind(state)
    try:
        extracted = _person("Hansen", "ext-1")
        structural = SimpleNamespace(
            name="scoring_service.py", uuid="c1", summary="", labels=["Entity"],
            attributes={"structure_role": "file"},
        )
        view = SimpleNamespace(
            name="alice's coins", uuid="c2", summary="", labels=["Entity"],
            attributes={"is_view": True},
        )
        assert await _filter(hook, extracted, structural) is CandidateFilterDecision.EXCLUDE
        assert await _filter(hook, extracted, view) is CandidateFilterDecision.EXCLUDE
        assert backend.calls == []
        assert state.scores == {}
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# h. two person candidates: exact high chosen, alias medium not chosen -> p=other
# ---------------------------------------------------------------------------


async def test_two_candidates_proposal_names_the_other() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("Sam", "ext-1")
    sam = _person("Sam", "cand-sam")
    sam_lee = _person("Sam Lee", "cand-lee")
    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    token = _bind(state)
    try:
        assert await _filter(hook, extracted, sam) is CandidateFilterDecision.INCLUDE
        assert await _filter(hook, extracted, sam_lee) is CandidateFilterDecision.INCLUDE
        # Exact wins (high); alias is medium and not chosen.
        assert state.result_for("ext-1", "cand-sam").band == "high"
        assert state.result_for("ext-1", "cand-lee").band == "medium"

        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "cand-sam")
        band, _, proposed = parse_surface_match(recorder.surfaces_by_uuid()["cand-sam"][0])
        assert band == "high"
        assert proposed == "cand-lee"
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# j. conflicting role and no shared name -> EXCLUDE, nothing suggested
# ---------------------------------------------------------------------------


async def test_conflicting_role_without_a_shared_name_proposes_nothing() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("my brother", "ext-1")
    stale = _person("Carol", "cand-1")
    state = IdentityMatchState(
        reader=lambda uuid, ns: [_surface_json("Carol", role="sister")],
        namespace="default",
    )
    token = _bind(state)
    try:
        assert await _filter(hook, extracted, stale) is CandidateFilterDecision.EXCLUDE
        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "ext-1")
        assert "relation_conflict" in state.result_for("ext-1", "cand-1").reasons
        assert parse_surface_match(recorder.surfaces_by_uuid()["ext-1"][0]) == (None, (), None)
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# k. an EXCLUDE leaves a p exactly when the pair has evidence of being one person
# ---------------------------------------------------------------------------


async def _exclude_and_propose(
    extracted: Any, candidate: Any, surfaces: list[str]
) -> str | None:
    """Filter one pair, expect EXCLUDE, and return the proposal its new entity records."""
    state = IdentityMatchState(reader=lambda uuid, ns: surfaces, namespace="default")
    token = _bind(state)
    try:
        decision = await _filter(MenhirCandidateFilterHook(), extracted, candidate)
        assert decision is CandidateFilterDecision.EXCLUDE
        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, extracted.uuid)
        return parse_surface_match(recorder.surfaces_by_uuid()[extracted.uuid][0])[2]
    finally:
        _reset(token)


@pytest.mark.parametrize(
    ("extracted_name", "candidate_name", "surfaces"),
    [
        ("Hansen", "Hanson", []),
        ("Land", "Lan", []),
        ("Ms. Hansen", "Ms. Hanson", []),
        ("Hansen", "the chair", [_surface_json("Hanson")]),
        ("mom", "mother", []),
        ("Mom", "my mother", []),
        ("mom", "Linda", [_surface_json("Linda", role="mother")]),
        # Not a name match for the scorer, but the identity gate would let the LLM merge it.
        ("Dr. Ana Ruiz", "Ana Ruiz Vega", []),
    ],
)
async def test_exclude_with_evidence_leaves_a_proposal(
    extracted_name: str, candidate_name: str, surfaces: list[str]
) -> None:
    proposed = await _exclude_and_propose(
        _person(extracted_name, "ext-1"), _person(candidate_name, "cand-1"), surfaces
    )
    assert proposed == "cand-1"


async def test_same_name_split_by_a_relation_conflict_leaves_a_proposal() -> None:
    """The flag splits a pair the flag-off code merges by name, so it must stay reviewable."""
    proposed = await _exclude_and_propose(
        _person("Sam", "ext-1", summary="Sam is the user's sister"),
        _person("Sam", "cand-1"),
        [_surface_json("Sam", role="brother")],
    )
    assert proposed == "cand-1"


@pytest.mark.parametrize(
    ("extracted_name", "candidate_name", "surfaces"),
    [
        ("Priya", "brother", []),
        ("Priya", "Owen", []),
        ("brother", "sister", []),
        ("my sister", "Bob", [_surface_json("Bob", role="brother")]),
        ("mom", "teacher", []),
    ],
)
async def test_exclude_without_evidence_proposes_nothing(
    extracted_name: str, candidate_name: str, surfaces: list[str]
) -> None:
    proposed = await _exclude_and_propose(
        _person(extracted_name, "ext-1"), _person(candidate_name, "cand-1"), surfaces
    )
    assert proposed is None


async def test_unrelated_candidate_does_not_hide_the_near_name() -> None:
    """With both excluded, the proposal is the near name even when the other sorts first."""
    state = IdentityMatchState(
        reader=lambda uuid, ns: [_surface_json("Bob", role="brother")] if uuid == "a" else [],
        namespace="default",
    )
    token = _bind(state)
    try:
        extracted = _person("Hansen", "ext-1")
        for candidate in (_person("Bob", "a"), _person("Hanson", "z")):
            await _filter(MenhirCandidateFilterHook(), extracted, candidate)
        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "ext-1")
        assert parse_surface_match(recorder.surfaces_by_uuid()["ext-1"][0])[2] == "z"
    finally:
        _reset(token)


@pytest.mark.parametrize(("candidate_name", "expected"), [("Owen", None), ("Priya Shah", "cand-1")])
async def test_unreadable_evidence_still_needs_a_similar_name(
    candidate_name: str, expected: str | None
) -> None:
    def _fail(uuid: str, ns: str) -> list[str]:
        raise RuntimeError("evidence backend down")

    state = IdentityMatchState(reader=_fail, namespace="default")
    token = _bind(state)
    try:
        extracted = _person("Priya", "ext-1")
        decision = await _filter(
            MenhirCandidateFilterHook(), extracted, _person(candidate_name, "cand-1")
        )
        assert decision is CandidateFilterDecision.INCLUDE
        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        recorder.record(extracted, "ext-1")
        assert parse_surface_match(recorder.surfaces_by_uuid()["ext-1"][0])[2] == expected
    finally:
        _reset(token)


async def test_bare_role_never_changes_the_band() -> None:
    """"mom" and "mother" earn a suggestion only: the pair stays separate, not linked."""
    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    token = _bind(state)
    try:
        await _filter(MenhirCandidateFilterHook(), _person("mom", "e"), _person("mother", "c"))
        result = state.result_for("e", "c")
        assert (result.band, result.reasons) == ("low", ("name_none", "relation_unknown"))
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# l. pre-resolution RESOLVE (self) -> no b/c/p
# ---------------------------------------------------------------------------


async def test_resolution_to_unscored_uuid_writes_no_match_keys() -> None:
    hook = MenhirCandidateFilterHook()
    extracted = _person("Sam", "ext-1")
    sam = _person("Sam", "cand-1")
    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    token = _bind(state)
    try:
        assert await _filter(hook, extracted, sam) is CandidateFilterDecision.INCLUDE
        recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
        # Pre-resolution RESOLVE to the canonical self uuid, which no candidate scored.
        recorder.record(extracted, "self-uuid")
        assert parse_surface_match(recorder.surfaces_by_uuid()["self-uuid"][0]) == (None, (), None)
    finally:
        _reset(token)


# ---------------------------------------------------------------------------
# e. flag off -> no reader call, no state bound
# ---------------------------------------------------------------------------


async def test_flag_off_binds_no_state() -> None:
    from menhir.infrastructure.graphiti_client import GraphitiClient

    client = GraphitiClient(
        client=SimpleNamespace(), entity_types_mode="off", entity_mention_surfaces_mode="off"
    )
    state, binding = client._install_identity_match(None, group_id="")  # noqa: SLF001
    assert state is None and binding is None
    assert identity_match_state.get() is None


async def test_flag_on_without_surfaces_or_types_is_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from menhir.infrastructure import graphiti_client_add_episode
    from menhir.infrastructure.graphiti_client import GraphitiClient
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    backend = _FakeBackend({})
    # Identity match on, but entity types off -> effective off.
    client = GraphitiClient(
        client=SimpleNamespace(),
        identity_match_mode="on",
        entity_types_mode="off",
        entity_mention_surfaces_mode="on",
        graph_backend=backend,
    )
    monkeypatch.setattr(
        graphiti_client_add_episode, "_IDENTITY_MATCH_PREREQUISITES_WARNED", False
    )
    for _ in range(2):
        state, binding = client._install_identity_match(fence, group_id="")  # noqa: SLF001
        assert state is None and binding is None
    assert backend.calls == []
    # The operator is told once, not per episode.
    assert caplog.text.count("identity match is disabled") == 1


# ---------------------------------------------------------------------------
# budget: at most IDENTITY_EVIDENCE_READS_PER_EPISODE reads per call
# ---------------------------------------------------------------------------


async def test_read_budget_is_bounded(monkeypatch) -> None:
    from menhir.infrastructure import identity_match_state as st

    monkeypatch.setattr(st, "IDENTITY_EVIDENCE_READS_PER_EPISODE", 2)
    backend = _FakeBackend({"c1": [], "c2": [], "c3": []})
    state = IdentityMatchState(reader=backend.reader, namespace="default")
    assert await state.evidence_for("c1") == []
    assert await state.evidence_for("c2") == []
    # Over budget -> None (evidence_unavailable), and no third read.
    assert await state.evidence_for("c3") is None
    assert backend.calls == ["c1", "c2"]


async def test_evidence_cache_reuses_one_read() -> None:
    backend = _FakeBackend({"c1": [_surface_json("Sam")]})
    state = IdentityMatchState(reader=backend.reader, namespace="default")
    assert await state.evidence_for("c1") == [_surface_json("Sam")]
    assert await state.evidence_for("c1") == [_surface_json("Sam")]
    assert backend.calls == ["c1"]


# ---------------------------------------------------------------------------
# End to end through GraphitiClient.add_episode (fake native simulates the fork)
# ---------------------------------------------------------------------------


class _ForkNative:
    """Fake native add_episode that runs the fork's filter-then-resolve sequence.

    For each (extracted, candidate) pair it calls the candidate filter hook exactly as the fork
    does, keeps the pair only on INCLUDE, resolves the extracted node to the surviving candidate
    (or to itself when none survives) and reports that through the resolution trace.
    """

    def __init__(self, hook: MenhirCandidateFilterHook, *, keep_new: bool = False) -> None:
        self._hook = hook
        self._keep_new = keep_new
        self.driver = SimpleNamespace()
        self.kwargs: dict[str, Any] = {}
        self.extracted: Any = None
        self.candidates: list[Any] = []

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
        **kwargs: Any,
    ) -> Any:
        self.kwargs = {"resolution_trace": resolution_trace, "publish_fence": publish_fence}
        extracted = self.extracted
        surviving = []
        for candidate in self.candidates:
            decision = await self._hook.filter_candidate(
                SimpleNamespace(extracted_node=extracted, candidate_node=candidate)
            )
            if decision is CandidateFilterDecision.INCLUDE:
                surviving.append(candidate)
        if self._keep_new or not surviving:
            resolved = extracted.uuid
        else:
            resolved = surviving[0].uuid
        if resolution_trace is not None:
            resolution_trace.record_node_resolution(extracted, resolved)
        return SimpleNamespace(
            episode=SimpleNamespace(uuid="ep-1"), edges=[], resolved=resolved
        )


async def _drive_client(
    native: _ForkNative,
    *,
    mode: str,
    backend: _FakeBackend | None,
    extracted: Any,
    candidates: list[Any],
    fence: Any = None,
) -> Any:
    from menhir.infrastructure.graphiti_client import GraphitiClient

    native.extracted = extracted
    native.candidates = candidates
    client = GraphitiClient(
        client=native,
        identity_match_mode=mode,
        entity_types_mode="on",
        entity_mention_surfaces_mode="on" if fence is not None else "off",
        graph_backend=backend,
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


def _forwarded_fence(native: _ForkNative) -> Any:
    """The fence the native received (a copy with this call's extras appended)."""
    return native.kwargs["publish_fence"]


async def _surface_writes(fence: Any) -> list[dict[str, Any]]:
    class _Tx:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def execute(self, query: str, params: dict[str, Any] | None = None):
            self.calls.append((query, dict(params or {})))
            return []

    tx = _Tx()
    await fence.after_write_extras[-1](tx, episode_uuid="ep-1", entity_edge_uuids=[])
    # One statement carries every entity, as `rows`.
    return [row for query, params in tx.calls if "m.surfaces" in query for row in params["rows"]]


async def test_end_to_end_near_name_kept_new_with_proposal() -> None:
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook)
    backend = _FakeBackend({})
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    result = await _drive_client(
        native, mode="on", backend=backend,
        extracted=_person("Hansen", "ext-1"),
        candidates=[_person("Hanson", "cand-1")],
        fence=fence,
    )
    assert result.resolved == "ext-1"  # kept new
    writes = await _surface_writes(_forwarded_fence(native))
    assert len(writes) == 1
    surface = writes[0]["surfaces"][0]
    band, reasons, proposed = parse_surface_match(surface)
    assert band == "low"
    assert reasons[0] == "name_near"
    assert proposed == "cand-1"
    assert writes[0]["uuid"] == "ext-1"


async def test_end_to_end_exact_name_resolves_and_high_band() -> None:
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook)
    backend = _FakeBackend({})
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    result = await _drive_client(
        native, mode="on", backend=backend,
        extracted=_person("Sam", "ext-1"),
        candidates=[_person("Sam", "cand-1")],
        fence=fence,
    )
    assert result.resolved == "cand-1"
    writes = await _surface_writes(_forwarded_fence(native))
    surface = writes[0]["surfaces"][0]
    band, _, _ = parse_surface_match(surface)
    assert band == "high"
    assert writes[0]["uuid"] == "cand-1"


async def test_end_to_end_two_included_candidates_kept_new_proposes_best() -> None:
    """Both candidates INCLUDE, the node is kept new: no band, p is the best-scoring candidate."""
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook, keep_new=True)
    backend = _FakeBackend({})
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    result = await _drive_client(
        native, mode="on", backend=backend,
        extracted=_person("Sam", "ext-1"),
        candidates=[_person("Sam", "cand-sam"), _person("Sam Lee", "cand-lee")],
        fence=fence,
    )
    assert result.resolved == "ext-1"  # kept new
    writes = await _surface_writes(_forwarded_fence(native))
    assert len(writes) == 1
    surface = writes[0]["surfaces"][0]
    band, reasons, proposed = parse_surface_match(surface)
    assert band is None
    assert reasons == ()
    assert proposed == "cand-sam"  # exact "Sam" (high) beats alias "Sam Lee" (medium)
    assert writes[0]["uuid"] == "ext-1"

async def test_end_to_end_flag_off_no_read_no_match_keys() -> None:
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook)
    backend = _FakeBackend({"cand-1": [_surface_json("Hanson")]})
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    result = await _drive_client(
        native, mode="off", backend=backend,
        extracted=_person("Hansen", "ext-1"),
        candidates=[_person("Hanson", "cand-1")],
        fence=fence,
    )
    # Flag off: no state was bound, the filter made no exclusion, the reader was never called.
    assert result.resolved == "cand-1"
    assert backend.calls == []
    writes = await _surface_writes(_forwarded_fence(native))
    surface = writes[0]["surfaces"][0]
    assert parse_surface_match(surface) == (None, (), None)


async def test_proposal_tie_breaks_by_uuid_ascending() -> None:
    """Two excluded candidates with equal scores: the proposal is the smaller uuid."""
    from menhir.domain.identity_match import MatchResult

    state = IdentityMatchState(namespace="default")
    equal = MatchResult(score=2, band="low", reasons=("name_alias", "relation_unknown"))
    state.record("ext-1", "cZ", equal)
    state.exclude("ext-1", "cZ")
    state.record("ext-1", "cA", equal)
    state.exclude("ext-1", "cA")
    recorder = SurfaceRecorder(match_lookup=match_lookup_for(state))
    recorder.record(_person("Hansen", "ext-1"), "ext-1")
    _, _, proposed = parse_surface_match(recorder.surfaces_by_uuid()["ext-1"][0])
    assert proposed == "cA"


async def test_state_reset_after_call() -> None:
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook)
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    await _drive_client(
        native, mode="on", backend=_FakeBackend({}),
        extracted=_person("Sam", "ext-1"),
        candidates=[_person("Sam", "cand-1")],
        fence=fence,
    )
    assert identity_match_state.get() is None


async def test_publish_rollback_writes_no_surfaces() -> None:
    """Case i: surfaces are written only inside the publish tx; a rollback (extra never run) writes none.

    The fence extra is the sole writer, and it is only invoked by the fence's ``after_write`` inside
    the publish transaction. Simulating a rollback by never invoking the extra leaves nothing
    written while the extra remains the only writer.
    """
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence

    hook = MenhirCandidateFilterHook()
    native = _ForkNative(hook)
    fence = MenhirPublishFence(ClaimFence("q", "w", NOW, "ns", "twin"), GateFence(0))
    await _drive_client(
        native, mode="on", backend=_FakeBackend({}),
        extracted=_person("Hansen", "ext-1"),
        candidates=[_person("Hanson", "cand-1")],
        fence=fence,
    )
    # The surfaces extra is present in the forwarded fence, but nothing has been written yet: only
    # running it inside the tx produces the SET statements.
    forwarded = _forwarded_fence(native)
    assert len(forwarded.after_write_extras) == 4
    assert forwarded.after_write_extras[-1].__name__ == "extra"
    # Running the extra writes; a rollback simply never runs it.
    writes = await _surface_writes(forwarded)
    assert writes and writes[0]["uuid"] == "ext-1"



# ---------------------------------------------------------------------------
# An excluded pair stays excluded when the pooled dedupe prompt proposes it anyway
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bound", [True, False])
async def test_gate_vetoes_a_pair_the_filter_excluded(bound: bool) -> None:
    from graphiti_core.identity_gate import IdentityGateDecision

    from menhir.infrastructure.graphiti_resolution_policy import MenhirIdentityGateHook

    state = IdentityMatchState(reader=lambda uuid, ns: [], namespace="default")
    state.exclude("ext-sam", "cand")
    token = _bind(state) if bound else None
    try:
        gate = MenhirIdentityGateHook()

        async def decide(extracted: Any) -> Any:
            return await gate.evaluate_identity_gate(SimpleNamespace(
                extracted_node=extracted, candidate_node=_person("Sam Lee", "cand"), edges=[],
            ))

        excluded = await decide(_person("Sam", "ext-sam"))
        assert excluded is (IdentityGateDecision.VETO if bound else IdentityGateDecision.ALLOW)
        # Exclusion is per pair: another node may still merge into the same candidate.
        assert await decide(_person("Sam", "ext-other")) is IdentityGateDecision.ALLOW
    finally:
        if token is not None:
            _reset(token)


async def test_telemetry_does_not_count_an_excluded_person_as_offered() -> None:
    from menhir.infrastructure import graphiti_resolution_policy as policy

    policy.start_resolution_telemetry()
    token = _bind(IdentityMatchState(reader=lambda uuid, ns: [], namespace="default"))
    try:
        await _filter(
            MenhirCandidateFilterHook(), _person("Hansen", "ext-1"), _person("Hanson", "cand-1")
        )
        details = policy._resolution_telemetry.get().as_details()
        assert details["candidate_count_max"] == 0
        assert details["no_candidates_new"] == 1
    finally:
        _reset(token)
        policy._resolution_telemetry.set(None)
