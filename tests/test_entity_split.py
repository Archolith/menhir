from __future__ import annotations

import copy
import json
from contextlib import contextmanager

import pytest

from menhir.domain import entity_split as es
from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms

pytestmark = pytest.mark.unit

_MISSING = object()


def _node(
    uuid: str,
    *,
    labels: tuple[str, ...] = ("Entity",),
    properties: dict | None = None,
    relationships: list[dict] | None = None,
) -> dict:
    return {
        "uuid": uuid,
        "labels": list(labels),
        "properties": dict(properties or {}),
        "relationships": list(relationships or []),
    }


def _rel(
    rel_type: str,
    *,
    direction: str = "out",
    properties: dict | None = None,
    peer_uuid: str | None = None,
    peer_labels: tuple[str, ...] = (),
) -> dict:
    return {
        "type": rel_type,
        "direction": direction,
        "properties": dict(properties or {}),
        "peer_uuid": peer_uuid,
        "peer_labels": list(peer_labels),
    }


def _mention(
    episode: str | None, *, direction: str = "in", peer_labels: tuple[str, ...] = ("Episodic",)
) -> dict:
    return _rel(
        "MENTIONS", direction=direction, peer_uuid=episode, peer_labels=peer_labels
    )


def _fact(
    fact_uuid: object = "f1",
    *,
    episodes: object = _MISSING,
    peer_uuid: str | None = "peer-1",
    peer_labels: tuple[str, ...] = ("Entity",),
    extra: dict | None = None,
) -> dict:
    props: dict = {"fact": "synthetic fact"}
    if fact_uuid is not _MISSING:
        props["uuid"] = fact_uuid
    if episodes is not _MISSING:
        props["episodes"] = episodes
    if extra:
        props.update(extra)
    return _rel(
        "RELATES_TO",
        properties=props,
        peer_uuid=peer_uuid,
        peer_labels=peer_labels,
    )


def _signals(uuid: str = "orig-1", **overrides: object) -> me.NodeSignals:
    base: dict = {
        "uuid": uuid,
        "exists": True,
        "ineligible_role": False,
        "namespace": "default",
        "freshness": "ACTIVE",
        "scope": "PERSISTENT",
        "user_flagged": False,
        "conflict_status": None,
        "source_retention_protected": False,
        "memory_retired": False,
        "restored_from_merge": None,
        "merged_from": (),
    }
    base.update(overrides)
    return me.NodeSignals(**base)


def _snapshot_envelope(body: dict) -> dict:
    return {
        "schema_version": ms.SCHEMA_VERSION,
        "checksum": ms.compute_checksum(body),
        "body": body,
    }


class TestConstantsAndRefusal:
    def test_refusal_code_values(self) -> None:
        assert es.NOT_FOUND == "not_found"
        assert es.NOT_ELIGIBLE == "not_eligible"
        assert es.INVALID_NAME == "invalid_name"
        assert es.NO_EPISODES == "no_episodes"
        assert es.EPISODE_NOT_LINKED == "episode_not_linked"
        assert es.ALL_EPISODES == "all_episodes"
        assert es.TOO_MANY == "too_many"
        assert es.EMBEDDING_UNAVAILABLE == "embedding_unavailable"
        assert es.CHANGED == "changed"
        assert es.UNDO_BLOCKED == "undo_blocked"

    def test_limits(self) -> None:
        assert es.MAX_SPLIT_EPISODES == 500
        assert es.MAX_SPLIT_FACTS == 2000
        assert es.MAX_SPLIT_NAME_CHARS == 200

    def test_split_refused_attributes(self) -> None:
        exc = es.SplitRefused(es.TOO_MANY, {"count": 3, "limit": 2})
        assert isinstance(exc, ValueError)
        assert exc.code == es.TOO_MANY
        assert exc.details == {"count": 3, "limit": 2}
        assert "3" not in str(exc)


class TestNormalizeSplitName:
    def test_collapses_whitespace_and_strips(self) -> None:
        assert es.normalize_split_name("  Mira \t Sol \n Vega  ") == "Mira Sol Vega"

    def test_exact_limit_is_allowed(self) -> None:
        name = "N" * es.MAX_SPLIT_NAME_CHARS
        assert es.normalize_split_name(name) == name

    @pytest.mark.parametrize(
        "bad",
        [
            123,
            None,
            "   ",
            "\t\n",
            "N" * (es.MAX_SPLIT_NAME_CHARS + 1),
            "Bad\x00Name",
            "Bad\x7fName",
        ],
    )
    def test_invalid_names_raise_without_leaking_name(self, bad: object) -> None:
        sentinel = "SecretRequestedName"
        if isinstance(bad, str) and bad.strip():
            payload: object = bad.replace("Bad", sentinel)
            if sentinel not in str(payload):
                payload = f"{payload}{sentinel}"
        else:
            payload = bad
        with pytest.raises(es.SplitRefused) as excinfo:
            es.normalize_split_name(payload)
        exc = excinfo.value
        assert exc.code == es.INVALID_NAME
        assert sentinel not in str(exc)
        assert sentinel not in json.dumps(exc.details)


class TestCheckSplitEligible:
    def test_clean_signals_are_eligible(self) -> None:
        assert es.check_split_eligible(_signals()) is None

    def test_missing_original_is_not_found(self) -> None:
        with pytest.raises(es.SplitRefused) as excinfo:
            es.check_split_eligible(_signals(exists=False))
        assert excinfo.value.code == es.NOT_FOUND

    def test_source_retention_protected_does_not_refuse(self) -> None:
        signals = _signals(source_retention_protected=True)
        assert es.check_split_eligible(signals) is None

    def test_restored_from_merge_does_not_refuse(self) -> None:
        signals = _signals(restored_from_merge="old-survivor")
        assert es.check_split_eligible(signals) is None

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"ineligible_role": True}, me.INELIGIBLE_ROLE),
            ({"freshness": "COMPRESSED"}, me.NON_ACTIVE_FRESHNESS),
            ({"scope": "PROMOTED"}, me.PROMOTED_SCOPE),
            ({"user_flagged": True}, me.USER_FLAGGED),
            ({"memory_retired": True}, me.MEMORY_RETIRED),
            ({"conflict_status": "pending_llm_review"}, me.PROTECTED_CONFLICT),
            ({"conflict_status": " Unresolved "}, me.PROTECTED_CONFLICT),
            ({"scope": "CANDIDATE"}, me.UNMERGEABLE_SCOPE),
        ],
    )
    def test_other_merge_vetoes_refuse_with_reason(
        self, overrides: dict, reason: str
    ) -> None:
        with pytest.raises(es.SplitRefused) as excinfo:
            es.check_split_eligible(_signals(**overrides))
        exc = excinfo.value
        assert exc.code == es.NOT_ELIGIBLE
        assert exc.details["reason"] == reason


class TestSelectEpisodes:
    def test_returns_sorted_unique_picks(self) -> None:
        original = _node(
            "orig-1",
            relationships=[_mention("e1"), _mention("e2"), _mention("e3")],
        )
        picks = es.select_episodes(
            original, ["e3", "e1", "e3"], visible_episode_uuids={"e1", "e2", "e3"}
        )
        assert picks == ("e1", "e3")

    @pytest.mark.parametrize("requested", [None, [], ["", "   ", None]])
    def test_no_episodes(self, requested: object) -> None:
        with pytest.raises(es.SplitRefused) as excinfo:
            es.select_episodes(
                _node("orig-1"), requested, visible_episode_uuids=set()
            )
        assert excinfo.value.code == es.NO_EPISODES

    def test_too_many_checked_before_linking(self) -> None:
        requested = [f"e{i}" for i in range(es.MAX_SPLIT_EPISODES + 1)]
        with pytest.raises(es.SplitRefused) as excinfo:
            es.select_episodes(
                _node("orig-1"), requested, visible_episode_uuids=set()
            )
        exc = excinfo.value
        assert exc.code == es.TOO_MANY
        assert exc.details["count"] == es.MAX_SPLIT_EPISODES + 1
        assert exc.details["limit"] == es.MAX_SPLIT_EPISODES

    def test_cap_is_after_deduplication(self) -> None:
        original = _node(
            "orig-1", relationships=[_mention("e1"), _mention("e2")]
        )
        picks = es.select_episodes(
            original,
            ["e1"] * (es.MAX_SPLIT_EPISODES + 5),
            visible_episode_uuids={"e1", "e2"},
        )
        assert picks == ("e1",)

    def test_exactly_cap_is_allowed(self) -> None:
        all_uuids = [f"e{i}" for i in range(es.MAX_SPLIT_EPISODES + 1)]
        original = _node(
            "orig-1", relationships=[_mention(ep) for ep in all_uuids]
        )
        picks = es.select_episodes(
            original, all_uuids[:-1], visible_episode_uuids=set(all_uuids)
        )
        assert len(picks) == es.MAX_SPLIT_EPISODES

    def test_unlinked_details_only_name_episode_uuids(self) -> None:
        original = _node("orig-1", relationships=[_mention("e1")])
        with pytest.raises(es.SplitRefused) as excinfo:
            es.select_episodes(
                original,
                ["e1", "ghost"],
                visible_episode_uuids={"e1"},
            )
        exc = excinfo.value
        assert exc.code == es.EPISODE_NOT_LINKED
        assert exc.details == {"episode_uuids": ["ghost"]}

    def test_invisible_episode_refused_like_unknown(self) -> None:
        original = _node("orig-1", relationships=[_mention("e-hidden")])
        with pytest.raises(es.SplitRefused) as hidden:
            es.select_episodes(
                original, ["e-hidden"], visible_episode_uuids=set()
            )
        with pytest.raises(es.SplitRefused) as unknown:
            es.select_episodes(
                original, ["e-unknown"], visible_episode_uuids=set()
            )
        assert hidden.value.code == es.EPISODE_NOT_LINKED
        assert unknown.value.code == es.EPISODE_NOT_LINKED
        assert hidden.value.details == {"episode_uuids": ["e-hidden"]}
        assert unknown.value.details == {"episode_uuids": ["e-unknown"]}

    def test_last_live_mention_cannot_be_picked_with_invisible_mention(self) -> None:
        original = _node(
            "orig-1",
            relationships=[_mention("e1"), _mention("e-hidden")],
        )
        with pytest.raises(es.SplitRefused) as excinfo:
            es.select_episodes(
                original, ["e1"], visible_episode_uuids={"e1"}
            )
        assert excinfo.value.code == es.ALL_EPISODES

    def test_all_live_mentions_picked_refused(self) -> None:
        original = _node(
            "orig-1", relationships=[_mention("e1"), _mention("e2")]
        )
        with pytest.raises(es.SplitRefused) as excinfo:
            es.select_episodes(
                original, ["e1", "e2"], visible_episode_uuids={"e1", "e2"}
            )
        assert excinfo.value.code == es.ALL_EPISODES


class TestSplitMovedFact:
    def test_true_for_list_and_tuple_episodes(self) -> None:
        rel_list = _fact("f1", episodes=["e1", "e2"])
        rel_tuple = _fact("f1", episodes=("e1", "e2"))
        assert es.is_split_moved_fact(
            rel_list, original_uuid="orig-1", episodes=("e1", "e2")
        )
        assert es.is_split_moved_fact(
            rel_tuple, original_uuid="orig-1", episodes=("e1", "e2")
        )

    def test_expired_facts_count_same(self) -> None:
        rel = _fact(
            "f1",
            episodes=["e1"],
            extra={"expired_at": "2020-01-01", "invalid_at": "2020-01-02"},
        )
        assert es.is_split_moved_fact(
            rel, original_uuid="orig-1", episodes=("e1",)
        )

    @pytest.mark.parametrize(
        "rel",
        [
            _mention("e1"),
            _rel("RELATES_TO", properties={"uuid": "f1", "episodes": ["e1"]}),
            _fact("", episodes=["e1"]),
            _fact(None, episodes=["e1"]),
            _fact(123, episodes=["e1"]),
            _fact("f1", episodes=["e1"], peer_labels=("Episodic",)),
            _fact("f1", episodes=["e1"], peer_uuid=None),
            _fact("f1", episodes=["e1"], peer_uuid="orig-1"),
            _fact("f1"),
            _fact("f1", episodes=[]),
            _fact("f1", episodes="e1"),
            _fact("f1", episodes=["e1", "e9"]),
        ],
    )
    def test_false_cases(self, rel: dict) -> None:
        assert not es.is_split_moved_fact(
            rel, original_uuid="orig-1", episodes=("e1",)
        )


class TestAssertionRouting:
    def test_episode_grounding_routes_moves_or_stays(self) -> None:
        moving = es.AssertionGrounding("s1", ("e1",))
        staying = es.AssertionGrounding("s2", ("e9",))
        assert es.route_assertion(moving, ("e1",)) == es.ASSERTION_MOVES
        assert es.route_assertion(staying, ("e1",)) == es.ASSERTION_STAYS

    def test_turn_grounding_routes_all_outcomes(self) -> None:
        unsourced = es.AssertionGrounding("s1", ())
        moves = es.AssertionGrounding("s2", ("e1", "e2"))
        both = es.AssertionGrounding("s3", ("e1", "e9"))
        stays = es.AssertionGrounding("s4", ("e9",))
        assert es.route_assertion(unsourced, ("e1", "e2")) == es.ASSERTION_UNSOURCED
        assert es.route_assertion(moves, ("e1", "e2")) == es.ASSERTION_MOVES
        assert es.route_assertion(both, ("e1", "e2")) == es.ASSERTION_CITES_BOTH
        assert es.route_assertion(stays, ("e1", "e2")) == es.ASSERTION_STAYS

    def test_plan_routes_all_assertion_cases(self) -> None:
        assertions = [
            es.AssertionGrounding("key-moves", ("e1",)),
            es.AssertionGrounding("key-moves", ("e2",)),
            es.AssertionGrounding("key-stays", ("e9",)),
            es.AssertionGrounding("key-both", ("e1", "e9")),
            es.AssertionGrounding("key-unsourced", ()),
            es.AssertionGrounding("key-disagree", ("e1",)),
            es.AssertionGrounding("key-disagree", ("e9",)),
        ]
        plan = es.plan_split(
            _node("orig-1"), ("e1", "e2"), assertions=assertions
        )
        assert plan.moved_source_keys == ("key-moves",)
        assert plan.assertions_citing_both == ("key-both", "key-disagree")
        assert plan.assertions_without_source == ("key-unsourced",)
        assert "key-stays" not in (
            plan.moved_source_keys
            + plan.assertions_citing_both
            + plan.assertions_without_source
        )


class TestPlanSplit:
    @pytest.mark.parametrize(
        "episodes",
        [["e1"], ("e1",), ["e1", "e9"], ("e1", "e9"), ["e9"], [], (), None, "e1"],
    )
    def test_plan_and_predicate_agree_on_every_episodes_shape(
        self, episodes: object
    ) -> None:
        rel = _fact("f1", episodes=episodes)
        plan = es.plan_split(_node("orig-1", relationships=[rel]), ("e1", "e2"))
        moves = es.is_split_moved_fact(
            rel, original_uuid="orig-1", episodes=("e1", "e2")
        )
        assert (plan.moved_fact_uuids == ("f1",)) is moves

    def test_only_picked_episodes_move_fact(self) -> None:
        original = _node("orig-1", relationships=[_fact("f1", episodes=["e1"])])
        plan = es.plan_split(original, ("e1", "e2"))
        assert plan.original_uuid == "orig-1"
        assert plan.episode_uuids == ("e1", "e2")
        assert plan.moved_fact_uuids == ("f1",)
        assert plan.facts_citing_both == ()
        assert plan.facts_without_source == ()
        assert plan.left_in_place == ()
        assert plan.mentions_moved == 0

    def test_both_sides_listed_as_citing_both(self) -> None:
        original = _node(
            "orig-1",
            relationships=[_fact("f1", episodes=["e1", "e9"])],
        )
        plan = es.plan_split(original, ("e1", "e2"))
        assert plan.moved_fact_uuids == ()
        assert plan.facts_citing_both == ("f1",)
        assert plan.facts_without_source == ()

    def test_no_source_facts_listed_sorted_unique(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact("f3"),
                _fact("f1", episodes=[]),
                _fact("f2", episodes="e1"),
                _fact("f1", episodes=[]),
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.facts_without_source == ("f1", "f2", "f3")
        assert plan.moved_fact_uuids == ()
        assert plan.facts_citing_both == ()

    def test_none_picked_fact_stays_silent(self) -> None:
        original = _node(
            "orig-1", relationships=[_fact("f1", episodes=["e9"])]
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ()
        assert plan.facts_citing_both == ()
        assert plan.facts_without_source == ()
        assert plan.left_in_place == ()

    def test_expired_facts_move(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact(
                    "f1",
                    episodes=["e1"],
                    extra={"expired_at": "2020-01-01", "invalid_at": "2020-01-02"},
                )
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ("f1",)

    def test_self_loop_is_left_in_place(self) -> None:
        original = _node(
            "orig-1",
            relationships=[_fact("f1", episodes=["e1"], peer_uuid="orig-1")],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ()
        assert plan.left_in_place == (("RELATES_TO", 1),)

    def test_peer_without_entity_label_is_left_in_place(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact("f1", episodes=["e1"], peer_labels=("Episodic",))
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ()
        assert plan.left_in_place == (("RELATES_TO", 1),)

    def test_relates_to_without_fact_is_left_in_place(self) -> None:
        rel = _rel(
            "RELATES_TO",
            properties={"uuid": "f1", "episodes": ["e1"]},
            peer_uuid="other",
            peer_labels=("Entity",),
        )
        original = _node("orig-1", relationships=[rel])
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ()
        assert plan.left_in_place == (("RELATES_TO", 1),)

    def test_parallel_fact_edges_give_two_entries(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact("f2", episodes=["e1"]),
                _fact("f2", episodes=["e1"]),
                _fact("f1", episodes=["e1"]),
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.moved_fact_uuids == ("f1", "f2", "f2")
        assert plan.left_in_place == ()

    def test_citing_both_parallel_edges_unique(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact("f1", episodes=["e1", "e9"]),
                _fact("f1", episodes=["e1", "e9"]),
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.facts_citing_both == ("f1",)

    def test_left_in_place_sorted_by_type_and_skips_special_types(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _mention("e1"),
                _rel("RETENTION_SOURCE", peer_uuid="e1", peer_labels=("Episodic",)),
                _rel("HAS_ASSERTION", properties={"source_key": "s1"}),
                _rel("PART_OF", peer_uuid="p1", peer_labels=("Entity",)),
                _rel("PART_OF", peer_uuid="p2", peer_labels=("Entity",)),
                _rel("CUSTOM", peer_uuid="c1", peer_labels=("Entity",)),
                _fact("f1", episodes=["e1"], peer_uuid="orig-1"),
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.left_in_place == (
            ("CUSTOM", 1),
            ("PART_OF", 2),
            ("RELATES_TO", 1),
        )

    def test_mentions_moved_counts_parallel_edges(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _mention("e1"),
                _mention("e1"),
                _mention("e2"),
                _mention("e1", peer_labels=("Entity",)),
                _mention("e1", direction="out"),
            ],
        )
        plan = es.plan_split(original, ("e1",))
        assert plan.mentions_moved == 2
        assert plan.left_in_place == ()

    def test_too_many_moved_facts(self) -> None:
        original = _node(
            "orig-1",
            relationships=[
                _fact(f"f{i}", episodes=["e1"])
                for i in range(es.MAX_SPLIT_FACTS + 1)
            ],
        )
        with pytest.raises(es.SplitRefused) as excinfo:
            es.plan_split(original, ("e1",))
        exc = excinfo.value
        assert exc.code == es.TOO_MANY
        assert exc.details["count"] == es.MAX_SPLIT_FACTS + 1
        assert exc.details["limit"] == es.MAX_SPLIT_FACTS


class TestSplitSnapshot:
    def test_round_trip_through_dumps_and_loads(self) -> None:
        snap = es.build_split_snapshot(
            name="Mira Sol",
            name_embedding=[0.25, -1, 2.5],
            labels=["Episodic", "Entity", "Entity"],
        )
        parsed = ms.loads(ms.dumps(snap))
        assert parsed["body"]["kind"] == "entity_split"
        loaded = es.load_split_snapshot(parsed)
        assert loaded == es.SplitSnapshot(
            name="Mira Sol",
            name_embedding=(0.25, -1.0, 2.5),
            labels=("Entity", "Episodic"),
        )

    def test_merge_snapshot_is_refused(self) -> None:
        merge_snap = ms.build_snapshot(
            survivor={"uuid": "s"}, absorbed={"uuid": "a"}
        )
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(merge_snap)

    def test_tampered_body_or_version_or_checksum_refused(self) -> None:
        snap = es.build_split_snapshot(
            name="Mira Sol", name_embedding=[1.0], labels=["Entity"]
        )
        tampered_body = copy.deepcopy(snap)
        tampered_body["body"]["name"] = "Other"
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(tampered_body)
        bad_version = copy.deepcopy(snap)
        bad_version["schema_version"] = 999
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(bad_version)
        bad_checksum = copy.deepcopy(snap)
        bad_checksum["checksum"] = "deadbeef"
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(bad_checksum)

    @pytest.mark.parametrize("kind", [None, "other_kind"])
    def test_missing_or_different_kind_refused(self, kind: object) -> None:
        body = {
            "name": "Mira Sol",
            "name_embedding": [1.0],
            "labels": ["Entity"],
        }
        if kind is not None:
            body["kind"] = kind
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(_snapshot_envelope(body))

    @pytest.mark.parametrize(
        "overrides",
        [
            {"name": "   "},
            {"name_embedding": []},
            {"name_embedding": [1.0, "x"]},
            {"name_embedding": [1.0, True]},
            {"name_embedding": [1.0, float("nan")]},
            {"name_embedding": [1.0, float("inf")]},
            {"labels": ["Episodic"]},
            {"labels": ["Entity", 5]},
        ],
    )
    def test_loader_refuses_malformed_body(self, overrides: dict) -> None:
        body = {
            "kind": "entity_split",
            "name": "Mira Sol",
            "name_embedding": [1.0],
            "labels": ["Entity"],
        }
        body.update(overrides)
        with pytest.raises(ms.SnapshotSchemaError):
            es.load_split_snapshot(_snapshot_envelope(body))

    @pytest.mark.parametrize(
        "embedding",
        [None, [], [1.0, float("nan")], [1.0, float("inf")]],
    )
    def test_builder_refuses_unavailable_embedding_without_name(
        self, embedding: object
    ) -> None:
        sentinel = "SecretName"
        with pytest.raises(es.SplitRefused) as excinfo:
            es.build_split_snapshot(
                name=sentinel, name_embedding=embedding, labels=["Entity"]
            )
        exc = excinfo.value
        assert exc.code == es.EMBEDDING_UNAVAILABLE
        assert sentinel not in str(exc)
        assert sentinel not in json.dumps(exc.details)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"name": "   ", "name_embedding": [1.0], "labels": ["Entity"]},
            {"name": "Mira", "name_embedding": [1.0], "labels": ["Episodic"]},
            {"name": "Mira", "name_embedding": [True], "labels": ["Entity"]},
            {"name": "Mira", "name_embedding": ["x"], "labels": ["Entity"]},
        ],
    )
    def test_builder_applies_other_schema_checks(self, kwargs: dict) -> None:
        with pytest.raises(ms.SnapshotSchemaError):
            es.build_split_snapshot(**kwargs)


class TestStateClassification:
    @pytest.mark.parametrize(
        ("original_present", "new_node", "audit_recorded", "split_state", "undo_state"),
        [
            (True, es.NEW_ABSENT, False, es.STATE_BEFORE, es.STATE_AFTER),
            (True, es.NEW_ABSENT, True, es.STATE_DRIFT, es.STATE_DRIFT),
            (True, es.NEW_FROM_THIS_SPLIT, False, es.STATE_DRIFT, es.STATE_DRIFT),
            (True, es.NEW_FROM_THIS_SPLIT, True, es.STATE_AFTER, es.STATE_BEFORE),
            (True, es.NEW_FOREIGN, False, es.STATE_DRIFT, es.STATE_DRIFT),
            (True, es.NEW_FOREIGN, True, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_ABSENT, False, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_ABSENT, True, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_FROM_THIS_SPLIT, False, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_FROM_THIS_SPLIT, True, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_FOREIGN, False, es.STATE_DRIFT, es.STATE_DRIFT),
            (False, es.NEW_FOREIGN, True, es.STATE_DRIFT, es.STATE_DRIFT),
        ],
    )
    def test_all_twelve_combinations_for_both_classifiers(
        self,
        original_present: bool,
        new_node: str,
        audit_recorded: bool,
        split_state: str,
        undo_state: str,
    ) -> None:
        state = es.SplitState(original_present, new_node, audit_recorded)
        assert es.classify_split_state(state) == split_state
        assert es.classify_split_undo_state(state) == undo_state

    def test_absent_new_with_audit_present_is_drift_for_both(self) -> None:
        state = es.SplitState(True, es.NEW_ABSENT, True)
        assert es.classify_split_state(state) == es.STATE_DRIFT
        assert es.classify_split_undo_state(state) == es.STATE_DRIFT

    def test_unknown_new_node_state_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            es.SplitState(True, "bogus", False)

    def test_fingerprint_is_deterministic_and_sensitive(self) -> None:
        state = es.SplitState(True, es.NEW_ABSENT, False)
        first = es.split_state_fingerprint(state, op_id="op-1")
        assert first == es.split_state_fingerprint(state, op_id="op-1")
        assert first == ms.compute_checksum(
            {
                "op_id": "op-1",
                "original_present": True,
                "new_node": es.NEW_ABSENT,
                "audit_recorded": False,
            }
        )
        assert len(first) == 64
        assert first != es.split_state_fingerprint(state, op_id="op-2")
        assert first != es.split_state_fingerprint(
            es.SplitState(True, es.NEW_ABSENT, True), op_id="op-1"
        )


class TestAuditEntries:
    def _plan_with_moves(self) -> es.SplitPlan:
        original = _node(
            "orig-1",
            relationships=[_fact("f1", episodes=["e1"])],
        )
        return es.plan_split(
            original,
            ("e1", "e2"),
            assertions=(es.AssertionGrounding("a1", ("e1",)),),
        )

    def test_entry_is_canonical_and_has_only_expected_fields(self) -> None:
        plan = self._plan_with_moves()
        entry = es.build_split_audit_entry(
            op_id="op-1",
            new_uuid="new-1",
            at="2026-01-01T00:00:00Z",
            plan=plan,
        )
        expected_payload = {
            "op_id": "op-1",
            "new_uuid": "new-1",
            "at": "2026-01-01T00:00:00Z",
            "episodes": 2,
            "facts": 1,
            "assertions": 1,
        }
        assert entry == json.dumps(
            expected_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        parsed = json.loads(entry)
        assert set(parsed) == {
            "op_id",
            "new_uuid",
            "at",
            "episodes",
            "facts",
            "assertions",
        }

    def test_substring_op_ids_do_not_match(self) -> None:
        entry = json.dumps(
            {"op_id": "op-10", "new_uuid": "op-1", "at": "t"}, sort_keys=True
        )
        other_field_only = json.dumps(
            {"op_id": "other", "new_uuid": "op-1", "at": "t"}, sort_keys=True
        )
        assert not es.has_split_audit_entry([entry, other_field_only], "op-1")

    def test_malformed_entries_survive_unchanged_in_order(self) -> None:
        matching = json.dumps({"op_id": "op-1", "new_uuid": "n1"})
        other = json.dumps({"op_id": "op-2", "new_uuid": "n2"})
        entries = [
            "not json",
            "[1, 2, 3]",
            "{}",
            matching,
            other,
            '{"op_id": 5}',
            matching,
        ]
        assert es.has_split_audit_entry(entries, "op-1")
        result = es.without_split_audit_entry(entries, "op-1")
        expected = [
            "not json",
            "[1, 2, 3]",
            "{}",
            other,
            '{"op_id": 5}',
        ]
        assert result == expected
        assert entries[0] == "not json"
        assert len(entries) == 7

    def test_none_entries(self) -> None:
        assert not es.has_split_audit_entry(None, "op-1")
        assert es.without_split_audit_entry(None, "op-1") == []


def _clean_record(**overrides: object) -> es.SplitRecord:
    base: dict = {
        "op_id": "op-1",
        "original_uuid": "orig-1",
        "new_uuid": "new-1",
        "episode_uuids": ("e1", "e2"),
        "moved_fact_uuids": ("f1",),
        "rebound_source_keys": ("s1",),
    }
    base.update(overrides)
    return es.SplitRecord(**base)


def _clean_nodes(
    record: es.SplitRecord,
) -> tuple[dict, dict]:
    plan = es.SplitPlan(
        original_uuid=record.original_uuid,
        episode_uuids=record.episode_uuids,
        moved_fact_uuids=record.moved_fact_uuids,
        facts_citing_both=(),
        facts_without_source=(),
        moved_source_keys=record.rebound_source_keys,
        assertions_citing_both=(),
        assertions_without_source=(),
        left_in_place=(),
        mentions_moved=0,
    )
    entry = es.build_split_audit_entry(
        op_id=record.op_id,
        new_uuid=record.new_uuid,
        at="2026-01-01T00:00:00Z",
        plan=plan,
    )
    original = _node(
        record.original_uuid, properties={"split_audit": [entry]}
    )
    new = _node(
        record.new_uuid,
        properties={
            "split_from": record.original_uuid,
            "split_by_op": record.op_id,
        },
    )
    return original, new


class TestUndoBlockers:
    def test_clean_undo_has_no_blockers(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        assert (
            es.undo_blockers(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=("s1",),
            )
            == ()
        )
        assert (
            es.check_undo_allowed(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=("s1",),
            )
            is None
        )

    def test_erased_or_deleted_moved_items_are_not_blockers(self) -> None:
        record = _clean_record(
            episode_uuids=("e1",),
            moved_fact_uuids=("f-gone",),
            rebound_source_keys=("s-gone",),
        )
        original, new = _clean_nodes(record)
        assert (
            es.undo_blockers(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=(),
            )
            == ()
        )

    def test_missing_nodes_return_only_missing_blockers(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        assert es.undo_blockers(
            record,
            original=None,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("original_missing"),)
        assert es.undo_blockers(
            record,
            original=original,
            new=None,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_missing"),)
        assert es.undo_blockers(
            record,
            original=None,
            new=None,
            new_assertion_source_keys=(),
        ) == (
            es.UndoBlocker("original_missing"),
            es.UndoBlocker("new_missing"),
        )

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("split_from", "other-original"),
            ("split_by_op", "other-op"),
        ],
    )
    def test_not_from_this_split(self, field: str, value: str) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["properties"][field] = value
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("not_from_this_split"),)

    @pytest.mark.parametrize("audit", [None, [], "[]"])
    def test_split_not_recorded(self, audit: object) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        if audit is None:
            original["properties"].pop("split_audit")
        else:
            original["properties"]["split_audit"] = audit
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("split_not_recorded"),)

    def test_new_has_absorbed(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["properties"]["merged_from"] = ["other"]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_has_absorbed"),)

    def test_new_was_split(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["properties"]["split_audit"] = ["{}"]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_was_split"),)

    @pytest.mark.parametrize(
        "protected",
        [
            {"user_flagged": True},
            {"memory_retired": True},
            {"conflict_status": "pending_llm_review"},
            {"conflict_status": " Unresolved "},
            {"conflict_status": "UNRESOLVED"},
        ],
    )
    def test_new_is_protected_cases(self, protected: dict) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["properties"].update(protected)
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_is_protected"),)

    def test_unprotected_new_node_has_no_protection_blocker(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["properties"].update(
            {
                "user_flagged": False,
                "memory_retired": False,
                "conflict_status": "resolved",
            }
        )
        assert (
            es.undo_blockers(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=(),
            )
            == ()
        )

    def test_new_mention_from_other_episode(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [_mention("e9"), _mention("e1")]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_mention", ("e9",)),)

    def test_new_fact_unknown_uuid_and_no_usable_uuid(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [_fact("f-new", episodes=["e1"])]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_fact", ("f-new",)),)

        new["relationships"] = [_fact(_MISSING, episodes=["e1"])]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_fact"),)

        new["relationships"] = [_fact("", episodes=["e1"])]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_fact"),)

    def test_fact_points_at_original(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [
            _fact("f1", episodes=["e1"], peer_uuid=record.original_uuid)
        ]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("fact_points_at_original", ("f1",)),)

    def test_new_retention_peer_not_in_episodes(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [
            _rel("RETENTION_SOURCE", peer_uuid="e1", peer_labels=("Episodic",)),
            _rel("RETENTION_SOURCE", peer_uuid="e9", peer_labels=("Episodic",)),
        ]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_retention"),)

    def test_new_assertion_source_keys(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=["s3", "s1", "s2", "s2"],
        ) == (es.UndoBlocker("new_assertion", ("s2", "s3")),)

    def test_new_relationship_unknown_types_sorted(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [
            _rel("PART_OF", peer_uuid="p1", peer_labels=("Entity",)),
            _rel("OWNS", peer_uuid="p2", peer_labels=("Entity",)),
            _rel("PART_OF", peer_uuid="p3", peer_labels=("Entity",)),
            _rel("HAS_ASSERTION", properties={"source_key": "s1"}),
        ]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=("s1",),
        ) == (es.UndoBlocker("new_relationship", ("OWNS", "PART_OF")),)

    def test_outgoing_or_non_episodic_mention_is_new_relationship(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [_mention("e1", direction="out")]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_relationship", ("MENTIONS",)),)

        new["relationships"] = [
            _mention("e1", peer_labels=("Entity",))
        ]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("new_relationship", ("MENTIONS",)),)

    def test_original_regained_mention_needs_both_nodes_and_recorded_episode(
        self,
    ) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        original["relationships"] = [_mention("e1")]
        new["relationships"] = [_mention("e1")]
        assert es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        ) == (es.UndoBlocker("original_regained_mention", ("e1",)),)

        new["relationships"] = []
        assert (
            es.undo_blockers(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=(),
            )
            == ()
        )

        original["relationships"] = [_mention("e9")]
        new["relationships"] = [_mention("e9")]
        blockers = es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=(),
        )
        assert all(
            blocker.reason != "original_regained_mention" for blocker in blockers
        )

    def test_several_blockers_keep_fixed_order(self) -> None:
        record = _clean_record(
            episode_uuids=("e1",),
            moved_fact_uuids=("f1",),
            rebound_source_keys=("s1",),
        )
        original = _node(
            record.original_uuid,
            properties={"split_audit": []},
            relationships=[_mention("e1")],
        )
        new = _node(
            record.new_uuid,
            properties={
                "split_from": "wrong-original",
                "split_by_op": record.op_id,
                "merged_from": ["m1"],
                "split_audit": ["{}"],
                "user_flagged": True,
            },
            relationships=[
                _mention("ghost"),
                _fact("f-unknown", episodes=["e1"]),
                _fact("f1", episodes=["e1"], peer_uuid=record.original_uuid),
                _rel("RETENTION_SOURCE", peer_uuid="e-ghost"),
                _rel("PART_OF", peer_uuid="p1", peer_labels=("Entity",)),
                _mention("e1"),
            ],
        )
        blockers = es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=("s-new",),
        )
        assert [blocker.reason for blocker in blockers] == [
            "not_from_this_split",
            "split_not_recorded",
            "new_has_absorbed",
            "new_was_split",
            "new_is_protected",
            "new_mention",
            "new_fact",
            "fact_points_at_original",
            "new_retention",
            "new_assertion",
            "new_relationship",
            "original_regained_mention",
        ]
        by_reason = {blocker.reason: blocker.uuids for blocker in blockers}
        assert by_reason["new_mention"] == ("ghost",)
        assert by_reason["new_fact"] == ("f-unknown",)
        assert by_reason["fact_points_at_original"] == ("f1",)
        assert by_reason["new_assertion"] == ("s-new",)
        assert by_reason["new_relationship"] == ("PART_OF",)
        assert by_reason["original_regained_mention"] == ("e1",)

    def test_check_undo_allowed_raises_undo_blocked_with_safe_details(self) -> None:
        record = _clean_record()
        original, new = _clean_nodes(record)
        new["relationships"] = [
            _fact(
                "f-new",
                episodes=["e1"],
                extra={"fact": "SecretFactText"},
            )
        ]
        with pytest.raises(es.SplitRefused) as excinfo:
            es.check_undo_allowed(
                record,
                original=original,
                new=new,
                new_assertion_source_keys=(),
            )
        exc = excinfo.value
        assert exc.code == es.UNDO_BLOCKED
        assert exc.details == {
            "blockers": [{"reason": "new_fact", "uuids": ["f-new"]}]
        }
        assert "SecretFactText" not in str(exc)
        assert "SecretFactText" not in json.dumps(exc.details)

    def test_check_undo_allowed_missing_node_still_undo_blocked(self) -> None:
        record = _clean_record()
        with pytest.raises(es.SplitRefused) as excinfo:
            es.check_undo_allowed(
                record,
                original=None,
                new=None,
                new_assertion_source_keys=(),
            )
        exc = excinfo.value
        assert exc.code == es.UNDO_BLOCKED
        assert exc.details == {
            "blockers": [
                {"reason": "original_missing", "uuids": []},
                {"reason": "new_missing", "uuids": []},
            ]
        }


class TestInputsNotMutated:
    def test_all_public_entry_points_leave_inputs_unchanged(self) -> None:
        original = _node(
            "orig-1",
            labels=("Entity", "Episodic"),
            properties={"split_audit": []},
            relationships=[
                _mention("e1"),
                _mention("e2"),
                _fact("f1", episodes=["e1"]),
                _rel("RETENTION_SOURCE", peer_uuid="e1", peer_labels=("Episodic",)),
            ],
        )
        requested = ["e1"]
        visible = {"e1", "e2"}
        assertions = [
            es.AssertionGrounding("a1", ("e1",)),
            es.AssertionGrounding("a2", ("e2",)),
        ]
        record = _clean_record(episode_uuids=("e1",), moved_fact_uuids=("f1",))
        new = _node(
            "new-1",
            properties={"split_from": "orig-1", "split_by_op": "op-1"},
            relationships=[_mention("e1")],
        )
        new_keys = ["s1"]
        labels = ["Entity", "Episodic"]
        embedding = [0.5, 1.5]
        snapshot = es.build_split_snapshot(
            name="Mira Sol", name_embedding=embedding, labels=labels
        )

        before = copy.deepcopy(
            {
                "original": original,
                "requested": requested,
                "assertions": assertions,
                "record": record,
                "new": new,
                "new_keys": new_keys,
                "labels": labels,
                "embedding": embedding,
                "snapshot": snapshot,
            }
        )

        es.normalize_split_name("  Mira Sol  ")
        es.check_split_eligible(_signals())
        picks = es.select_episodes(
            original, requested, visible_episode_uuids=visible
        )
        plan = es.plan_split(original, picks, assertions=assertions)
        entry = es.build_split_audit_entry(
            op_id="op-1", new_uuid="new-1", at="2026-01-01T00:00:00Z", plan=plan
        )
        entries = [entry]
        assert es.has_split_audit_entry(entries, "op-1")
        assert es.without_split_audit_entry(entries, "op-2") == entries
        loaded = es.load_split_snapshot(ms.loads(ms.dumps(snapshot)))
        assert loaded.name == "Mira Sol"
        es.undo_blockers(
            record,
            original=original,
            new=new,
            new_assertion_source_keys=new_keys,
        )

        after = {
            "original": original,
            "requested": requested,
            "assertions": assertions,
            "record": record,
            "new": new,
            "new_keys": new_keys,
            "labels": labels,
            "embedding": embedding,
            "snapshot": snapshot,
        }
        assert after == before


class _CopyTx:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(
        self, query: str, params: dict[str, object] | None = None
    ) -> list[dict[str, object]]:
        self.queries.append(query)
        if "AS marked" in query:
            return [{"epoch": 0, "erasing_ops": 0, "marked": []}]
        return []


class _FakeNeo4jWrite:
    def __init__(self) -> None:
        self.tx = _CopyTx()
        self.write_calls: list[dict[str, object]] = []

    def execute_write(self, work, **kwargs: object) -> object:
        self.write_calls.append(dict(kwargs))
        return work(self.tx)


class _FakeFenceLocks:
    @contextmanager
    def hold(self, keys: list[str]):
        yield


class _FakeFalkorCopy:
    cypher_engine = "falkor"

    def __init__(self) -> None:
        self.fence_locks = _FakeFenceLocks()
        self.calls: list[dict[str, object]] = []

    def execute(
        self, query: str, params: dict[str, object] | None = None, **kwargs: object
    ) -> list[dict[str, object]]:
        self.calls.append(dict(kwargs))
        if "AS marked" in query:
            return [{"epoch": 0, "erasing_ops": 0, "marked": []}]
        return []


def test_execute_copy_fenced_neo4j_forwards_timeout_to_execute_write() -> None:
    from menhir.infrastructure.publish_fence import execute_copy_fenced

    repo = _FakeNeo4jWrite()
    assert execute_copy_fenced(
        repo, "tenant-a", 0, [], lambda tx: "copied", timeout_s=7.5
    ) == "copied"
    assert repo.write_calls == [{"timeout_s": 7.5}]
    assert execute_copy_fenced(repo, "tenant-a", 0, [], lambda tx: "copied") == "copied"
    assert repo.write_calls[-1] == {}


def test_execute_copy_fenced_native_forwards_timeout_to_work_calls() -> None:
    from menhir.infrastructure.publish_fence import execute_copy_fenced

    repo = _FakeFalkorCopy()

    def work(tx: _CopyTx) -> str:
        tx.execute("RETURN 1 AS ok")
        return "copied"

    assert execute_copy_fenced(repo, "tenant-a", 0, [], work, timeout_s=4.0) == "copied"
    assert repo.calls[-1] == {"timeout_s": 4.0}
    assert execute_copy_fenced(repo, "tenant-a", 0, [], work) == "copied"
    assert repo.calls[-1] == {}
