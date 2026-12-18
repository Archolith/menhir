"""Stage 3 preflight evidence for ordinary synthetic graph rows, with no I/O or writes."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, replace

import pytest

from menhir.domain.structural_memory import is_structural_memory_row

pytestmark = pytest.mark.unit

_SCANNER_WRITER = "fixture-scanner"
_EPISODE_WRITER = "fixture-episode"
_FORMAT = "synthetic-preimage-v1"
# This is the fixture's historical spelling, independent of the live read policy.
_FIXTURE_DEFAULT = "default"
type _Cohort = tuple[str, str, str, str | None, str | None, str]
type _Entry = tuple[int, str, _Cohort, tuple[str, ...], str]


@dataclass(frozen=True)
class _Row:
    ordinal: int
    stable_id: str
    group: str | None
    stamp: str | None
    reviewed_scopes: tuple[str, ...]
    unaffected: tuple[tuple[str, str], ...] = (("content", "fixture content"),)
    writer: str = _EPISODE_WRITER
    label: str = "Episodic"
    subtype: str = "fixture-memory"
    excluded: bool = False


@dataclass(frozen=True)
class _Receipt:
    keys: tuple[tuple[int, str], ...]
    cohorts: tuple[tuple[_Cohort, int, tuple[int, ...], str], ...]
    default_ids: tuple[str, ...]
    unaffected_hashes: tuple[tuple[str, str], ...]
    sha256: str


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _fixture_scope(value: str) -> str | None:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        return None
    return _FIXTURE_DEFAULT if value == "" else value


def _classification(row: _Row, unaffected: dict[str, str]) -> str:
    if not all((row.writer, row.label, row.subtype)):
        raise ValueError("missing reviewed writer, label or subtype")
    # The positive structure predicate never proves ordinary ownership when it returns false.
    is_excluded = row.writer == _SCANNER_WRITER or is_structural_memory_row(unaffected)
    if row.excluded != is_excluded:
        raise ValueError("scanner or structure exclusion disagrees with reviewed fixture")
    if is_excluded:
        return "excluded"
    if set(unaffected) & {"structure_role", "structure_project", "structure_path"}:
        raise ValueError("unresolved structure marker in ordinary fixture")
    # This is only the ordinary owner seeded by this fixture, not a production allowlist.
    if (row.writer, row.label, row.subtype) != (_EPISODE_WRITER, "Episodic", "fixture-memory"):
        raise ValueError("unreviewed ordinary fixture owner")
    if len(row.reviewed_scopes) != 1:
        raise ValueError("expected exactly one reviewed ownership decision")
    reviewed = row.reviewed_scopes[0]
    if not reviewed or _fixture_scope(reviewed) != reviewed:
        raise ValueError("missing or malformed reviewed scope in ordinary cohort")
    raw = [_fixture_scope(spelling) for spelling in (row.group, row.stamp) if spelling is not None]
    if not raw or None in raw:
        raise ValueError("missing or malformed stored scope in ordinary cohort")
    if any(scope != reviewed for scope in raw):
        raise ValueError("competing stored or reviewed ownership")
    return "verified-default" if reviewed == _FIXTURE_DEFAULT else "verified-named"


def _freeze(rows: tuple[_Row, ...]) -> _Receipt:
    ids = [row.stable_id for row in rows]
    if not rows or any(not key or key != key.strip() for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("empty cohort or missing/duplicate stable identifier")
    keys = tuple((row.ordinal, row.stable_id) for row in rows)
    if any(type(ordinal) is not int for ordinal, _ in keys) or keys != tuple(enumerate(sorted(ids), start=1)):
        raise ValueError("reviewed ordinal or stable-ID order drift")

    buckets: dict[_Cohort, list[_Entry]] = defaultdict(list)
    default_ids = []
    entries: list[_Entry] = []
    for row in rows:
        unaffected = dict(row.unaffected)
        if len(unaffected) != len(row.unaffected):
            raise ValueError("duplicate unaffected field in preimage row")
        kind = _classification(row, unaffected)
        cohort = (row.writer, row.label, row.subtype, row.group, row.stamp, kind)
        if kind == "verified-default":
            default_ids.append(row.stable_id)
        entry = (row.ordinal, row.stable_id, cohort, row.reviewed_scopes, _digest(unaffected))
        buckets[cohort].append(entry)
        entries.append(entry)
    cohorts = tuple(
        (key, len(buckets[key]), tuple(entry[0] for entry in buckets[key]), _digest(buckets[key]))
        for key in sorted(buckets, key=_json)
    )
    unaffected_hashes = tuple((entry[1], entry[4]) for entry in entries)
    return _Receipt(keys, cohorts, tuple(default_ids), unaffected_hashes, _digest((_FORMAT, entries)))


def _require_frozen(receipt: _Receipt, observed: tuple[_Row, ...]) -> None:
    if _freeze(observed) != receipt:
        raise ValueError("preimage drift from the frozen fixture receipt")


_FIXTURE = (
    _Row(1, "a", "", None, (_FIXTURE_DEFAULT,)),
    _Row(2, "b", "", None, (_FIXTURE_DEFAULT,)),
    _Row(3, "c", "", _FIXTURE_DEFAULT, (_FIXTURE_DEFAULT,)),
    _Row(4, "d", "", "", (_FIXTURE_DEFAULT,)),
    _Row(5, "e", "FixtureTeam", "FixtureTeam", ("FixtureTeam",)),
    _Row(6, "f", "", None, (), writer=_SCANNER_WRITER, label="Entity", subtype="fixture-scanner", excluded=True),
    _Row(7, "g", "", None, (), (("structure_role", "file"),), label="Entity", excluded=True),
    _Row(8, "h", "", None, (), (("content", "File: fixture.py"), ("source", "project-scan")), excluded=True),
    _Row(9, "i", None, _FIXTURE_DEFAULT, (_FIXTURE_DEFAULT,)),
    _Row(10, "j", "FixtureTeam", None, ("FixtureTeam",)),
)


def test_exact_physical_cohorts_and_stable_ordinals_without_a_write_plan() -> None:
    frozen = _freeze(_FIXTURE)
    assert frozen.keys == (
        (1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e"),
        (6, "f"), (7, "g"), (8, "h"), (9, "i"), (10, "j"),
    )
    assert frozen.default_ids == ("a", "b", "c", "d", "i")
    assert frozen.sha256 == "6386a866107914981e10adaaf8fe3512779d3d6e2bc0e6245945061271bb02ab"
    assert {cohort: (count, ordinals) for cohort, count, ordinals, _ in frozen.cohorts} == {
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "", None, "verified-default"): (2, (1, 2)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "", "default", "verified-default"): (1, (3,)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "", "", "verified-default"): (1, (4,)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "FixtureTeam", "FixtureTeam", "verified-named"): (1, (5,)),
        (_SCANNER_WRITER, "Entity", "fixture-scanner", "", None, "excluded"): (1, (6,)),
        (_EPISODE_WRITER, "Entity", "fixture-memory", "", None, "excluded"): (1, (7,)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "", None, "excluded"): (1, (8,)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", None, "default", "verified-default"): (1, (9,)),
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "FixtureTeam", None, "verified-named"): (1, (10,)),
    }
    _require_frozen(frozen, _FIXTURE)


@pytest.mark.parametrize(
    ("index", "row", "message"),
    [
        (0, replace(_FIXTURE[0], writer=""), "missing reviewed writer"),
        (0, replace(_FIXTURE[0], writer="unknown-fixture-writer"), "unreviewed ordinary fixture owner"),
        (0, replace(_FIXTURE[0], label="EvidenceNamespaceFence"), "unreviewed ordinary fixture owner"),
        (0, replace(_FIXTURE[0], subtype="fixture-control"), "unreviewed ordinary fixture owner"),
        (0, replace(_FIXTURE[0], reviewed_scopes=("",)), "missing or malformed reviewed scope"),
        (0, replace(_FIXTURE[0], unaffected=(
            ("content", "different fixture content"), ("content", "fixture content"),
        )), "duplicate unaffected field"),
        (0, replace(_FIXTURE[0], unaffected=(
            ("structure_project", "fixture-project"), ("structure_path", "sample.py"),
        )), "unresolved structure marker"),
        (0, replace(_FIXTURE[0], reviewed_scopes=()), "exactly one reviewed ownership"),
        (0, replace(_FIXTURE[0], reviewed_scopes=(_FIXTURE_DEFAULT, "FixtureTeam")), "exactly one reviewed ownership"),
        (0, replace(_FIXTURE[0], reviewed_scopes=("FixtureTeam",)), "competing stored or reviewed ownership"),
        (0, replace(_FIXTURE[0], group=None), "missing or malformed stored scope"),
        (0, replace(_FIXTURE[0], stamp=" "), "missing or malformed stored scope"),
        (0, replace(_FIXTURE[0], stamp="FixtureTeam"), "competing stored or reviewed ownership"),
        (4, replace(_FIXTURE[4], group="fixtureteam"), "competing stored or reviewed ownership"),
        (5, replace(_FIXTURE[5], excluded=False), "scanner or structure exclusion"),
        (6, replace(_FIXTURE[6], excluded=False), "scanner or structure exclusion"),
        (7, replace(_FIXTURE[7], excluded=False), "scanner or structure exclusion"),
        (0, replace(_FIXTURE[0], stable_id=""), "missing/duplicate stable identifier"),
        (0, replace(_FIXTURE[0], stable_id="b"), "missing/duplicate stable identifier"),
        (0, replace(_FIXTURE[0], ordinal=2), "ordinal or stable-ID order drift"),
        (0, replace(_FIXTURE[0], ordinal=True), "ordinal or stable-ID order drift"),
    ],
)
def test_preflight_refuses_incomplete_or_competing_preimage(index: int, row: _Row, message: str) -> None:
    observed = (*_FIXTURE[:index], row, *_FIXTURE[index + 1:])
    with pytest.raises(ValueError, match=message):
        _freeze(observed)


@pytest.mark.parametrize(
    "observed",
    [
        _FIXTURE[:-1],
        (*_FIXTURE[:2], replace(_FIXTURE[2], stamp=""), replace(_FIXTURE[3], stamp="default"), *_FIXTURE[4:]),
        (replace(_FIXTURE[0], unaffected=(("content", "different fixture content"),)), *_FIXTURE[1:]),
        (*_FIXTURE[:6], replace(_FIXTURE[6], unaffected=(("structure_role", "directory"),)), *_FIXTURE[7:]),
        (*_FIXTURE[:4], replace(_FIXTURE[4], group="fixtureteam", stamp="fixtureteam",
                               reviewed_scopes=("fixtureteam",)), *_FIXTURE[5:]),
    ],
)
def test_original_receipt_refuses_drift_even_when_logical_default_matches(observed: tuple[_Row, ...]) -> None:
    frozen = _freeze(_FIXTURE)
    with pytest.raises(ValueError, match="preimage drift"):
        _require_frozen(frozen, observed)
    _require_frozen(frozen, _FIXTURE)


def test_field_order_does_not_change_receipt_but_source_order_drift_blocks() -> None:
    receipt = _freeze(_FIXTURE)
    reordered_fields = replace(_FIXTURE[7], unaffected=tuple(reversed(_FIXTURE[7].unaffected)))
    _require_frozen(receipt, (*_FIXTURE[:7], reordered_fields, *_FIXTURE[8:]))
    with pytest.raises(ValueError, match="ordinal or stable-ID order drift"):
        _require_frozen(receipt, tuple(reversed(_FIXTURE)))


def test_one_unaffected_field_changes_only_its_row_and_cohort_fingerprints() -> None:
    original = _freeze(_FIXTURE)
    changed = _freeze((replace(_FIXTURE[0], unaffected=(("content", "new fixture content"),)), *_FIXTURE[1:]))
    assert original.keys == changed.keys
    assert original.default_ids == changed.default_ids
    assert original.sha256 != changed.sha256
    original_rows = dict(original.unaffected_hashes)
    changed_rows = dict(changed.unaffected_hashes)
    assert original_rows.keys() == changed_rows.keys() == {row.stable_id for row in _FIXTURE}
    assert {key for key in original_rows if original_rows[key] != changed_rows[key]} == {"a"}
    original_cohorts = {key: (count, ordinals, digest) for key, count, ordinals, digest in original.cohorts}
    changed_cohorts = {key: (count, ordinals, digest) for key, count, ordinals, digest in changed.cohorts}
    assert original_cohorts.keys() == changed_cohorts.keys()
    assert {key for key in original_cohorts if original_cohorts[key] != changed_cohorts[key]} == {
        (_EPISODE_WRITER, "Episodic", "fixture-memory", "", None, "verified-default"),
    }
