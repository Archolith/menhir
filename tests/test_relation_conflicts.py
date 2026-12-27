"""Relation conflicts: contradictory relation evidence about one person.

Pure and offline: the detector reads only the evidence it is given. The table below covers every
rule: kin against kin (compatible or not), family against work, and the pairs that never conflict.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from menhir.domain.identity_match import roles_agree
from menhir.domain.relation_conflicts import (
    RelationConflict,
    RoleEvidence,
    find_relation_conflicts,
)

pytestmark = pytest.mark.unit

#: Two disjoint episode sets, so a family/work pair is judged on disjointness.
LEFT_EPISODES = ("episode-morning",)
RIGHT_EPISODES = ("episode-evening",)


def _evidence(label: str, episodes: tuple[str, ...]) -> RoleEvidence:
    return RoleEvidence(label=label, episodes=episodes)


def _keys(evidence: list[RoleEvidence]) -> list[str]:
    return [conflict.key for conflict in find_relation_conflicts(evidence)]


# ---------------------------------------------------------------------------
# The label-pair table: which pairs conflict and which do not
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left_label", "right_label", "expected"),
    [
        # kin against kin, incompatible: a conflict
        ("family:brother", "family:sister", True),
        ("family:mother", "family:father", True),
        ("family:mother_in_law", "family:mother", True),
        ("family:brother", "partner:wife", True),
        ("family:son", "partner:husband", True),
        # kin against kin, compatible through roles_agree (generic covers the specific)
        ("family:sibling", "family:brother", False),
        ("family:parent", "family:mother", False),
        ("family:child", "family:son", False),
        # kin against kin, compatible: both partner roles, one person over time
        ("partner:girlfriend", "partner:wife", False),
        ("partner:boyfriend", "partner:husband", False),
        # kin against kin, compatible: they differ only by a step prefix
        ("family:stepbrother", "family:brother", False),
        ("family:stepbrother", "family:sibling", False),
        ("family:stepsister", "family:sister", False),
        ("family:step_brother", "family:brother", False),
        ("family:step-brother", "family:sibling", False),
        # family against work: a conflict only on disjoint episodes
        ("family:brother", "coworker", True),
        ("family:mother", "manager_of", True),
        ("coworker", "family:brother", True),
        ("manager_of", "family:mother", True),
        # everything else never conflicts
        ("family:brother", "friend", False),
        ("friend", "coworker", False),
        ("partner:wife", "coworker", False),
        ("partner:wife", "manager_of", False),
        ("coworker", "manager_of", False),
    ],
)
def test_label_pair_conflicts(left_label: str, right_label: str, expected: bool) -> None:
    evidence = [
        _evidence(left_label, LEFT_EPISODES),
        _evidence(right_label, RIGHT_EPISODES),
    ]
    assert bool(_keys(evidence)) is expected


# ---------------------------------------------------------------------------
# Episode sets: disjoint, overlapping, identical, empty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left_episodes", "right_episodes", "expected"),
    [
        (("episode-morning",), ("episode-evening",), True),
        (("episode-morning",), ("episode-morning", "episode-evening"), True),
        (("episode-morning",), ("episode-morning",), False),
        ((), ("episode-evening",), True),
        ((), (), True),
    ],
)
def test_kin_conflict_ignores_episodes_except_identical_non_empty(
    left_episodes: tuple[str, ...], right_episodes: tuple[str, ...], expected: bool
) -> None:
    evidence = [
        _evidence("family:brother", left_episodes),
        _evidence("family:sister", right_episodes),
    ]
    assert bool(_keys(evidence)) is expected


@pytest.mark.parametrize(
    ("left_episodes", "right_episodes", "expected"),
    [
        (("episode-morning",), ("episode-evening",), True),
        (("episode-morning",), ("episode-morning", "episode-evening"), False),
        (("episode-morning",), ("episode-morning",), False),
        ((), ("episode-evening",), False),
        (("episode-morning",), (), False),
        ((), (), False),
    ],
)
def test_family_against_work_conflicts_only_on_disjoint_non_empty(
    left_episodes: tuple[str, ...], right_episodes: tuple[str, ...], expected: bool
) -> None:
    evidence = [
        _evidence("family:brother", left_episodes),
        _evidence("coworker", right_episodes),
    ]
    assert bool(_keys(evidence)) is expected


# ---------------------------------------------------------------------------
# Merging, ordering and the shape of a conflict
# ---------------------------------------------------------------------------


def test_same_label_evidence_is_merged_before_judging() -> None:
    evidence = [
        _evidence("family:brother", ("episode-evening",)),
        _evidence("family:brother", ("episode-morning", "episode-evening")),
        _evidence("family:sister", ("episode-morning",)),
    ]
    conflicts = find_relation_conflicts(evidence)
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.key == "family:brother|family:sister"
    assert conflict.left == RoleEvidence(
        label="family:brother", episodes=("episode-evening", "episode-morning")
    )
    assert conflict.right == RoleEvidence(label="family:sister", episodes=("episode-morning",))
    assert conflict.shared_episodes == ("episode-morning",)


def test_merged_episodes_make_a_family_work_pair_overlap() -> None:
    evidence = [
        _evidence("family:brother", ("episode-morning",)),
        _evidence("family:brother", ("episode-evening",)),
        _evidence("coworker", ("episode-evening",)),
    ]
    assert _keys(evidence) == []


def test_input_order_does_not_matter() -> None:
    evidence = [
        _evidence("family:brother", LEFT_EPISODES),
        _evidence("family:sister", RIGHT_EPISODES),
        _evidence("coworker", ("episode-night",)),
    ]
    forward = find_relation_conflicts(evidence)
    backward = find_relation_conflicts(list(reversed(evidence)))
    assert forward == backward
    assert [conflict.key for conflict in forward] == [
        "coworker|family:brother",
        "coworker|family:sister",
        "family:brother|family:sister",
    ]


def test_three_roles_give_each_conflicting_pair_once() -> None:
    evidence = [
        _evidence("family:brother", LEFT_EPISODES),
        _evidence("family:sister", RIGHT_EPISODES),
        _evidence("coworker", ("episode-night",)),
    ]
    conflicts = find_relation_conflicts(evidence)
    assert [conflict.key for conflict in conflicts] == [
        "coworker|family:brother",
        "coworker|family:sister",
        "family:brother|family:sister",
    ]
    assert len({conflict.key for conflict in conflicts}) == len(conflicts)
    for conflict in conflicts:
        assert conflict.left.label < conflict.right.label
        assert conflict.left.episodes == tuple(sorted(set(conflict.left.episodes)))
        assert conflict.right.episodes == tuple(sorted(set(conflict.right.episodes)))
        assert conflict.shared_episodes == tuple(sorted(conflict.shared_episodes))


def test_no_evidence_gives_no_conflict() -> None:
    assert find_relation_conflicts([]) == ()


def test_conflict_is_frozen() -> None:
    conflict = RelationConflict(
        key="family:brother|family:sister",
        left=_evidence("family:brother", LEFT_EPISODES),
        right=_evidence("family:sister", RIGHT_EPISODES),
        shared_episodes=(),
    )
    with pytest.raises(FrozenInstanceError):
        conflict.key = "other"


# ---------------------------------------------------------------------------
# roles_agree is public and spells roles the way identity_match does
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left_role", "right_role", "expected"),
    [
        ("brother", "brother", True),
        ("sibling", "brother", True),
        ("parent", "mother", True),
        ("child", "son", True),
        ("brother", "sister", False),
        ("mother-in-law", "mother", False),
    ],
)
def test_roles_agree_is_public(left_role: str, right_role: str, expected: bool) -> None:
    assert roles_agree(left_role, right_role) is expected
