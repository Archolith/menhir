"""Offline: MENTIONS surface tokens, restore-plan surface drops, and request_json privacy.

``mention_surface_tokens`` is the Python half of the merge's surface drift guard: one token per
covered MENTIONS edge whose ``surfaces`` is not null, ``"\\n".join([side, episode_uuid, *surfaces])``
with side ``a`` (absorbed) or ``s`` (survivor), sorted, repeats kept. The survivor side covers only
episodes that also mention the absorbed node. ``_build_restore_plan``'s ``mention_surface_drops``
is the unmerge half: on a shared episode, the absorbed surfaces the merge appended to the survivor
edge, which the restore subtracts from the survivor's CURRENT edge.

Surface text must never reach a journal ``request_json``: the coordinator recomputes the tokens at
apply time from the row's ``before_snapshot_json``, never from the request.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services import merge_coordinator
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.saga_reconcile_outcomes import REPLAYED
from menhir.services.unmerge_coordinator import UnmergeCoordinator

pytestmark = pytest.mark.unit

S, A = "s-uuid", "a-uuid"
SECRET = "SECRET-SURFACE-TEXT"


class _StubJournal:
    def __init__(self) -> None:
        self.ready_calls = 0

    def _ensure_ready(self) -> None:
        self.ready_calls += 1


def _coordinator() -> UnmergeCoordinator:
    return UnmergeCoordinator(graph_adapter=None, journal=_StubJournal())


def _rel(rtype, direction, peer, props=None, peer_labels=("Entity",)):
    return {
        "type": rtype,
        "direction": direction,
        "properties": dict(props or {}),
        "peer_uuid": peer,
        "peer_labels": list(peer_labels),
        "peer_identity": {"uuid": peer},
    }


def _node(uuid, rels):
    return {"uuid": uuid, "labels": ["Entity"], "properties": {"uuid": uuid, "name": uuid},
            "relationships": rels}


def _plan(absorbed_rels, survivor_rels=()):
    return _coordinator()._build_restore_plan(
        _node(S, list(survivor_rels)), _node(A, list(absorbed_rels))
    )


def _surf(text):
    return json.dumps({"k": "person", "s": text}, sort_keys=True, separators=(",", ":"))


def _mention(ep, surfaces):
    """An in-MENTIONS rel from an Episodic peer; surfaces=None is a null surfaces property."""
    props = {"surfaces": None} if surfaces is None else {"surfaces": [_surf(t) for t in surfaces]}
    return _rel("MENTIONS", "in", ep, props, ("Episodic",))


def _tok(side, ep, *texts):
    return "\n".join([side, ep, *[_surf(t) for t in texts]])


def _tokens(survivor_rels, absorbed_rels):
    return ms.mention_surface_tokens(_node(S, list(survivor_rels)), _node(A, list(absorbed_rels)))


def _drops(absorbed_rels, survivor_rels=()):
    return _plan(absorbed_rels, survivor_rels)["mention_surface_drops"]


# =========================================================================== tokens
def test_tokens_absorbed_only_episode():
    """Fails if an absorbed-only episode's surfaces are omitted (they move onto the survivor)."""
    tokens = _tokens([], [_mention("ep-1", ["Sam", "Samuel"])])
    assert tokens == [_tok("a", "ep-1", "Sam", "Samuel")]


def test_tokens_shared_episode_both_sides():
    """Fails if either side of a shared episode is dropped from the drift guard."""
    tokens = _tokens([_mention("ep-1", ["Sam"])], [_mention("ep-1", ["my brother"])])
    assert tokens == [_tok("a", "ep-1", "my brother"), _tok("s", "ep-1", "Sam")]


def test_tokens_survivor_edge_on_episode_absorbed_does_not_mention_is_excluded():
    """Fails if a survivor-only episode leaks in: the merge does not move or append to that edge."""
    tokens = _tokens(
        [_mention("ep-solo", ["Sam"]), _mention("ep-shared", ["Sam"])],
        [_mention("ep-shared", ["my brother"])],
    )
    assert tokens == [_tok("a", "ep-shared", "my brother"), _tok("s", "ep-shared", "Sam")]


def test_tokens_null_surfaces_produce_no_token():
    """Fails if a null surfaces property yields a token (null means no surfaces were recorded)."""
    assert _tokens([_mention("ep-1", None)], [_mention("ep-1", None)]) == []
    assert _tokens([], [_mention("ep-1", None)]) == []


def test_tokens_survivor_null_on_shared_episode_yields_no_s_token():
    """Fails if a survivor edge with null surfaces on a shared episode emits an 's' token."""
    tokens = _tokens([_mention("ep-1", None)], [_mention("ep-1", ["my brother"])])
    assert tokens == [_tok("a", "ep-1", "my brother")]


def test_tokens_absorbed_null_edge_still_makes_episode_shared_for_survivor():
    """Fails if the absorbed edge is only counted when it has surfaces: the survivor's surfaces on
    that episode are still appended to by the merge, so they are still guarded."""
    tokens = _tokens([_mention("ep-1", ["Sam"])], [_mention("ep-1", None)])
    assert tokens == [_tok("s", "ep-1", "Sam")]


def test_tokens_empty_list_surfaces_produce_a_token_with_no_surfaces():
    """Fails if [] is conflated with null: an empty list is a recorded value and must be guarded,
    so a surface appearing there later is drift."""
    tokens = _tokens([_mention("ep-1", [])], [_mention("ep-1", [])])
    assert tokens == [_tok("a", "ep-1"), _tok("s", "ep-1")]


def test_tokens_non_episodic_peer_excluded():
    """Fails if a MENTIONS edge from a non-Episodic peer (or an out edge) is treated as covered."""
    props = {"surfaces": [_surf("Sam")]}
    absorbed = [
        _rel("MENTIONS", "in", "peer-1", props, ("Entity",)),
        _rel("MENTIONS", "out", "ep-1", props, ("Episodic",)),
    ]
    survivor = [_rel("MENTIONS", "in", "peer-1", props, ("Entity",))]
    assert _tokens(survivor, absorbed) == []


def test_tokens_missing_peer_uuid_excluded():
    """Fails if an edge with no peer uuid emits a token or makes an episode count as shared."""
    props = {"surfaces": [_surf("Sam")]}
    absorbed = [_rel("MENTIONS", "in", None, props, ("Episodic",))]
    survivor = [_mention("ep-1", ["Sam"])]
    assert _tokens(survivor, absorbed) == []


def test_tokens_parallel_edges_repeat_tokens():
    """Fails if parallel edges are de-duplicated: the guard compares multiplicity."""
    tokens = _tokens(
        [_mention("ep-1", ["Sam"]), _mention("ep-1", ["Sam"])],
        [_mention("ep-1", ["my brother"]), _mention("ep-1", ["my brother"])],
    )
    assert tokens == [
        _tok("a", "ep-1", "my brother"), _tok("a", "ep-1", "my brother"),
        _tok("s", "ep-1", "Sam"), _tok("s", "ep-1", "Sam"),
    ]


def test_tokens_output_sorted():
    """Fails if tokens come back in input order instead of sorted (the guard compares as sets,
    but the recorded/expected list contract is sorted)."""
    tokens = _tokens(
        [_mention("ep-z", ["Zed"]), _mention("ep-a", ["Ann"])],
        [_mention("ep-z", ["zed brother"]), _mention("ep-a", ["ann brother"])],
    )
    assert tokens == [
        _tok("a", "ep-a", "ann brother"), _tok("a", "ep-z", "zed brother"),
        _tok("s", "ep-a", "Ann"), _tok("s", "ep-z", "Zed"),
    ]
    assert tokens == sorted(tokens)


# =========================================================================== drops
def test_drops_absorbed_minus_survivor_on_shared_episode():
    """Fails if the restore drops nothing (absorbed surfaces would stay fabricated on the survivor)
    or drops the survivor's own surfaces too."""
    drops = _drops([_mention("ep-1", ["my brother"])], [_mention("ep-1", ["Sam"])])
    assert drops == [{"episode_uuid": "ep-1", "surfaces": [_surf("my brother")]}]


def test_drops_survivor_null_drops_all_absorbed_surfaces():
    """Fails if a null survivor surfaces property is treated as 'nothing to drop': the merge
    appended every absorbed surface onto that edge, so the restore must drop them all."""
    drops = _drops([_mention("ep-1", ["A", "B"])], [_mention("ep-1", None)])
    assert drops == [{"episode_uuid": "ep-1", "surfaces": [_surf("A"), _surf("B")]}]


def test_drops_both_share_a_surface_only_the_difference_is_dropped():
    """Fails if a surface both nodes already had is dropped from the survivor (it was the
    survivor's own provenance, not the merge's addition)."""
    drops = _drops([_mention("ep-1", ["Y", "Z"])], [_mention("ep-1", ["X", "Y"])])
    assert drops == [{"episode_uuid": "ep-1", "surfaces": [_surf("Z")]}]


def test_drops_identical_sets_produce_no_entry():
    """Fails if an empty drop entry is emitted for a shared episode whose sets already match."""
    drops = _drops([_mention("ep-1", ["Y", "X"])], [_mention("ep-1", ["X", "Y"])])
    assert drops == []


def test_drops_absorbed_only_episode_no_entry_it_is_rebound_instead():
    """Fails if an absorbed-only episode gets a drop entry instead of (only) a rebound: its edge
    to the survivor is deleted whole by the restore, not subtracted from."""
    plan = _plan(
        [_mention("ep-only", ["A"]), _mention("ep-shared", ["B"])],
        [_mention("ep-shared", ["S"])],
    )
    assert plan["mention_surface_drops"] == [
        {"episode_uuid": "ep-shared", "surfaces": [_surf("B")]}
    ]
    assert plan["rebound_episodes"] == ["ep-only"]


def test_drops_parallel_absorbed_edges_union_deduped_in_first_appearance_order():
    """Fails if parallel absorbed edges are not unioned, are deduped in sorted order, or repeat a
    surface the merge appended only once."""
    drops = _drops(
        [_mention("ep-1", ["A", "B"]), _mention("ep-1", ["B", "C", "A"])],
        [_mention("ep-1", ["B"])],
    )
    assert drops == [{"episode_uuid": "ep-1", "surfaces": [_surf("A"), _surf("C")]}]


def test_drops_survivor_parallel_edges_union_is_subtracted():
    """Fails if only the survivor's first parallel edge is subtracted from."""
    drops = _drops(
        [_mention("ep-1", ["X", "Y", "Z"])],
        [_mention("ep-1", ["X"]), _mention("ep-1", ["Y"])],
    )
    assert drops == [{"episode_uuid": "ep-1", "surfaces": [_surf("Z")]}]


def test_drops_absorbed_null_surfaces_produce_no_entry():
    """Fails if a null absorbed surfaces property yields a drop entry (nothing was appended)."""
    assert _drops([_mention("ep-1", None)], [_mention("ep-1", ["Sam"])]) == []


def test_drops_sorted_by_episode_uuid():
    """Fails if drop entries come back in input order instead of sorted by episode uuid."""
    drops = _drops(
        [_mention("ep-z", ["Z"]), _mention("ep-a", ["A"])],
        [_mention("ep-z", ["Sz"]), _mention("ep-a", ["Sa"])],
    )
    assert drops == [
        {"episode_uuid": "ep-a", "surfaces": [_surf("A")]},
        {"episode_uuid": "ep-z", "surfaces": [_surf("Z")]},
    ]


def test_drops_nothing_anywhere_is_empty():
    """Fails if a merge with no MENTIONS surfaces anywhere produces spurious drop entries."""
    assert _drops([], []) == []
    assert _drops([_rel("MENTIONS", "in", "ep-1", {}, ("Episodic",))],
                  [_rel("MENTIONS", "in", "ep-1", {}, ("Episodic",))]) == []


# =========================================================================== journal privacy
def _modes(monkeypatch, merge: str | None = None, delete: str | None = None) -> None:
    for name, value in (("MENHIR_AUTO_MERGE_MODE", merge), ("MENHIR_AUTO_DELETE_MODE", delete)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


_BOTH = {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False}
_GONE = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}


def _encoded_mention(ep, texts):
    props = {} if texts is None else {"surfaces": [_surf(t) for t in texts]}
    return {"type": "MENTIONS", "direction": "in", "properties": props,
            "peer_uuid": ep, "peer_labels": ["Episodic"], "peer_identity": ep}


class _Graph:
    """Fake graph whose snapshot carries MENTIONS surfaces, including the secret text."""

    def __init__(self, state=None):
        self.state = dict(state or _BOTH)
        self.stamp = None
        self.merge_calls = 0
        self.capture_calls = 0
        self.expected_mention_surfaces = None
        self.merge_kwargs = None
        self.last_snapshot = None

    def evaluate_merge_eligibility(self, survivor_uuid, absorbed_uuid):
        return SimpleNamespace(allowed=True, reason_code=None, diagnostics={},
                               survivor_lineage=(), absorbed_lineage=())

    def capture_merge_snapshot(self, survivor_uuid, absorbed_uuid, *, similarity=None):
        self.capture_calls += 1
        survivor = ms.encode_node(
            uuid=survivor_uuid, labels=["Entity"], properties={"uuid": survivor_uuid},
            relationships=[_encoded_mention("ep-shared", ["Sam"])],
        )
        absorbed = ms.encode_node(
            uuid=absorbed_uuid, labels=["Entity"], properties={"uuid": absorbed_uuid},
            relationships=[
                _encoded_mention("ep-shared", [SECRET]),
                _encoded_mention("ep-only", [SECRET]),
            ],
        )
        self.last_snapshot = ms.build_snapshot(
            survivor=survivor, absorbed=absorbed, similarity=similarity
        )
        return self.last_snapshot

    def read_merge_copy_epoch(self, survivor_uuid):
        return 0

    def merge_copy_refusal(self, survivor_uuid, absorbed_uuid, *, read_epoch):
        return None if read_epoch == 0 else "epoch_moved"

    def undo_copy_refusal(self, survivor_uuid, *, read_epoch, anchor_uuids):
        return None if read_epoch == 0 else "epoch_moved"

    def fetch_merge_state(self, survivor_uuid, absorbed_uuid):
        return {**self.state, "last_merge_op_id": self.stamp}

    def merge_entity(self, survivor_uuid, absorbed_uuid, *, similarity, read_epoch, operation_id=None,
                     expected_fact_uuids=None, expected_mention_surfaces=None):
        self.merge_calls += 1
        self.merge_kwargs = {
            "similarity": similarity,
            "operation_id": operation_id,
            "expected_fact_uuids": expected_fact_uuids,
            "expected_mention_surfaces": (
                list(expected_mention_surfaces)
                if expected_mention_surfaces is not None else None
            ),
        }
        self.expected_mention_surfaces = self.merge_kwargs["expected_mention_surfaces"]
        self.state = dict(_GONE)
        self.stamp = operation_id
        return {"merged": 1}


@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _rows(journal) -> list[dict]:
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM graph_operations")]


def _merge(coord) -> dict:
    return coord.merge(survivor_uuid="s", absorbed_uuid="a", similarity=0.97)


def _snapshot_tokens(snapshot_json) -> list[str]:
    body = ms.load_snapshot(ms.loads(snapshot_json))
    return ms.mention_surface_tokens(
        ms.decode_node(body["survivor"]), ms.decode_node(body["absorbed"])
    )


def _crashed_prepared_row(monkeypatch, coord, journal) -> dict:
    """A merge that crashed right after PREPARE: the row is PREPARED and nothing was applied."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "on")
    with monkeypatch.context() as m:
        m.setattr(coord, "_apply", lambda request, owner_token: {"merged": 0, "crashed": True})
        _merge(coord)
    (row,) = journal.list_by_state("PREPARED")
    return row


def test_request_json_never_carries_surface_text_but_snapshot_does(monkeypatch, journal):
    """Fails if surface text (or the tokens carrying it) is written into request_json, which is
    not erasable; the tokens must be recomputed from before_snapshot_json at apply time."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "on")
    graph = _Graph()
    coord = MergeCoordinator(graph_adapter=graph, journal=journal)

    merged = coord.merge(survivor_uuid="s", absorbed_uuid="a", similarity=0.97)

    assert merged["merged"] == 1, merged
    rows = _rows(journal)
    assert rows
    for row in rows:
        assert SECRET not in (row["request_json"] or ""), row["request_json"]
        assert "expected_mention_surfaces" not in (row["request_json"] or "")
    # Non-vacuous: the secret really is in the snapshot the tokens were computed from.
    assert any(SECRET in (r["before_snapshot_json"] or "") for r in rows)
    (row,) = rows
    expected = _snapshot_tokens(row["before_snapshot_json"])
    assert expected, "snapshot carried no surface tokens; the privacy assertion would be vacuous"
    assert SECRET in "\n".join(expected)
    assert graph.expected_mention_surfaces == expected
    assert graph.merge_kwargs["expected_mention_surfaces"] == expected


def test_crash_replay_recomputes_tokens_from_snapshot_not_request(monkeypatch, journal):
    """Fails if a replayed PREPARED row merges without the surface guard (tokens read from the
    request, where they must never be stored) or leaks surface text into request_json."""
    graph = _Graph()
    coord = MergeCoordinator(graph_adapter=graph, journal=journal)
    row = _crashed_prepared_row(monkeypatch, coord, journal)
    assert graph.merge_calls == 0
    assert SECRET not in (row["request_json"] or "")

    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "on")
    outcome, _ = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == REPLAYED
    assert graph.merge_calls == 1
    expected = _snapshot_tokens(row["before_snapshot_json"])
    assert expected, "snapshot carried no surface tokens; the replay assertion would be vacuous"
    assert graph.expected_mention_surfaces == expected
    assert graph.merge_kwargs["expected_mention_surfaces"] == expected
    fresh = journal.get(row["op_id"])
    assert fresh["state"] == "COMMITTED"
    assert SECRET not in (fresh["request_json"] or "")


def test_snapshot_mention_surface_tokens_none_for_unloadable_snapshot():
    """Fails if an unloadable snapshot yields [] instead of None: [] would arm the guard with an
    empty expected set and abstain on every live surface, None disables it (no inverse exists)."""
    assert merge_coordinator._snapshot_mention_surface_tokens(None) is None
    assert merge_coordinator._snapshot_mention_surface_tokens("not json") is None
    assert merge_coordinator._snapshot_mention_surface_tokens("") is None
