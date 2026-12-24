"""E3 Phase 1: pin exact legacy Python namespace bindings in the offline suite."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from textwrap import dedent

import pytest

from tests._namespace_assignment_census import (
    FENCE,
    LOGICAL,
    PARTITION,
    STAMP,
    findings_for,
)

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
OWNER = ROOT / "src" / "menhir" / "infrastructure"
PATTERNS = ("episode_stamping*.py", "view_write_repository*.py")
BASELINE = Path(__file__).parent / "data" / "namespace_assignment_phase1_baseline.json"
SAMPLE = "synthetic_repository.py"


def _owner_sources(root: Path):
    return sorted({path for pattern in PATTERNS for path in root.glob(pattern)})


def _baseline(path: Path = BASELINE) -> Counter:
    rows = json.loads(path.read_text(encoding="utf-8"))
    counts = Counter()
    for row in rows:
        key = tuple(row[k] for k in ("path", "scope", "target", "expression", "origin", "expected", "context"))
        assert all(key[:6]), f"Incomplete baseline key: {key}"
        assert key not in counts, f"Duplicate baseline key: {key}"
        assert isinstance(row["occurrences"], int) and row["occurrences"] > 0
        assert row["removal_gate"].strip(), f"Missing removal gate: {key}"
        counts[key] = row["occurrences"]
    return counts


def _compare(findings, budget):
    outstanding = budget.copy()
    new = []
    for row in findings:
        if outstanding[row.key] <= 0:
            new.append(row.description())
        else:
            outstanding[row.key] -= 1
    stale = [(key, n) for key, n in outstanding.items() if n]
    return new, stale


def test_only_exact_legacy_assignments_remain_in_named_owner_modules():
    sources = _owner_sources(OWNER)
    assert {"episode_stamping.py", "view_write_repository_write.py"} <= {p.name for p in sources}
    findings = [row for path in sources for row in findings_for(path.read_text(encoding="utf-8"), path.name)]
    new, stale = _compare(findings, _baseline())
    assert not (new or stale), "\n".join([
        "E3 Phase 1: use the correct domain helper for new namespace bindings; do not extend the baseline mechanically.",
        *(f"New: {line}" for line in new),
        *(f"Stale: {key!r} (remove {count})" for key, count in stale),
    ])


def test_new_modules_under_owner_prefix_are_in_the_census(tmp_path):
    for name in ("episode_stamping_extra.py", "view_write_repository_extra.py", "other.py"):
        (tmp_path / name).write_text("data = {'group_id': ''}", encoding="utf-8")
    findings = [
        row for path in _owner_sources(tmp_path) for row in findings_for(path.read_text(encoding="utf-8"), path.name)
    ]
    assert [row.path for row in findings] == ["episode_stamping_extra.py", "view_write_repository_extra.py"]


def test_baseline_rejects_an_extra_copy_a_changed_site_and_a_stale_entry():
    first = findings_for("params = {'group_id': ''}", SAMPLE)[0]
    moved = findings_for("\n\nparams = {'group_id': ''}", SAMPLE)[0]
    changed_map = findings_for("params = {'group_id': '', 'other': 0}", SAMPLE)[0]
    changed_value = findings_for("params = {'group_id': 'default'}", SAMPLE)[0]
    changed_sink = findings_for("other = {'group_id': ''}", SAMPLE)[0]
    budget = Counter({first.key: 1})
    assert _compare([moved], budget) == ([], [])
    assert _compare([first, moved], budget) == ([moved.description()], [])
    assert _compare([changed_map], budget) == ([changed_map.description()], [(first.key, 1)])
    assert _compare([changed_value], budget) == ([changed_value.description()], [(first.key, 1)])
    assert _compare([changed_sink], budget) == ([changed_sink.description()], [(first.key, 1)])
    assert _compare([], budget) == ([], [(first.key, 1)])


def test_same_shape_fence_maps_cannot_reuse_another_sites_allowance():
    source = (
        "from menhir.domain.namespace import normalize_namespace as normalize\n"
        "key = normalize(incoming)\n"
        "query('x', {'namespace_key': key, 'label': 'expected'})"
    )
    (first,) = findings_for(source, SAMPLE)
    budget = Counter({first.key: 1})
    for changed in (
        source.replace("normalize(incoming)", "normalize(other)"),
        source.replace("'label': 'expected'", "'label': 'different'"),
        source.replace("query(", "other_query("),
        source.replace("query('x', {", "query('x', data={"),
    ):
        (replacement,) = findings_for(changed, SAMPLE)
        assert _compare([replacement], budget) == ([replacement.description()], [(first.key, 1)])


@pytest.mark.parametrize(("body", "target", "expected"), [
    ("namespace = 'default'", "namespace", LOGICAL),
    ("namespace = namespace or ''", "namespace", LOGICAL),
    ("group_id: str = incoming", "group_id", PARTITION),
    ("group_id, other = incoming, 0", "group_id", PARTITION),
    ("if (group_id := incoming): pass", "group_id", PARTITION),
    ("attrs.group_id = incoming", "attrs.group_id", PARTITION),
    ("params['namespace'] = incoming", "params['namespace']", STAMP),
    ("params['group_id'] += incoming", "params['group_id']", PARTITION),
    ("params = dict(group_id=incoming)", "map keyword['group_id']", PARTITION),
    ("params.update(namespace=incoming)", "map keyword['namespace']", STAMP),
    ("params.setdefault('namespace')", "setdefault['namespace']", STAMP),
    ("params = {'group_id': raw for raw in items}", "dict comprehension['group_id']", PARTITION),
    ("params = {'group_id': normalize_namespace(incoming)}", "map['group_id']", PARTITION),
    ("params = {'namespace': namespace_to_group_id(incoming)}", "map['namespace']", STAMP),
    ("params = {'namespace_key': namespace_to_group_id(incoming)}", "map['namespace_key']", FENCE),
    ("params = {'guard_fence_keys': incoming}", "map['guard_fence_keys']", FENCE),
    ("value = incoming\ncopy = value\nparams = {'group_id': copy}", "map['group_id']", PARTITION),
    ("value = namespace_to_group_id(incoming)\nif flag: value = incoming\nparams = {'group_id': value}",
     "map['group_id']", PARTITION),
    ("value = namespace_to_group_id(incoming) if flag else incoming\nparams = {'group_id': value}",
     "map['group_id']", PARTITION),
    ("stamp = fake\nparams = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("ns_domain.stamped_namespace = fake\nparams = {'namespace': ns_domain.stamped_namespace(incoming)}",
     "map['namespace']", STAMP),
    ("secondary = ns_domain\nsecondary.stamped_namespace = fake\n"
     "params = {'namespace': ns_domain.stamped_namespace(incoming)}", "map['namespace']", STAMP),
    ("def override():\n    global stamp\n    stamp = fake\n"
     "params = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("def owner():\n    copy = stamp\n    def override():\n        nonlocal copy\n        copy = fake\n"
     "    return {'namespace': copy(incoming)}", "map['namespace']", STAMP),
    ("[stamp := fake for item in values]\nparams = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("from sample import *\nparams = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("def owner(fn=(stamp := fake)):\n    pass\n"
     "params = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("class Eager:\n    params = {'namespace': later(incoming)}\nlater = stamp",
     "map['namespace']", STAMP),
    ("def stamp(value): return value\nparams = {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("def helper(stamp):\n    return {'namespace': stamp(incoming)}", "map['namespace']", STAMP),
    ("def helper(stamp):\n    def middle():\n        def inner():\n            return {'namespace': stamp(incoming)}",
     "map['namespace']", STAMP),
])
def test_planted_unverified_bindings_are_rejected(body, target, expected):
    imports = dedent("""
        from menhir.domain.namespace import normalize_namespace, namespace_to_group_id
        from menhir.domain.namespace import stamped_namespace as stamp
        from menhir.domain import namespace as ns_domain
    """)
    rows = findings_for(imports + body, SAMPLE)
    assert [(row.target, row.expected) for row in rows] == [(target, expected)]
    assert rows[0].path == SAMPLE and rows[0].line > 4 and rows[0].expression
    assert expected in rows[0].description()


@pytest.mark.parametrize("body", [
    "namespace = normalize_namespace(incoming)",
    "value = group(incoming)\ncopy = value\nparams = {'group_id': copy}",
    "distinct = stamp(incoming)\nparams['namespace'] = distinct",
    "params = {'namespace': ns_domain.stamped_namespace(incoming)}",
    "def test_scope(incoming):\n    from menhir.domain.namespace import stamped_namespace as s\n"
    "    return {'ns_stamped': s(incoming)}",
    "params = {'group_id': group(incoming) if flag else group(other)}",
    "binding = group(incoming) if flag else group(other)\nparams = {'group_id': binding}",
    "copy = ns_domain.stamped_namespace\nparams = {'namespace': copy(incoming)}",
    "params = dict(group_ids=groups(incoming))",
    "params.update(namespace=stamp(incoming))",
    "def receive(namespace=None):\n    return {'description': '', 'bootstrap_scope': ''}",
    "values = {'label': 'namespace', 'text': 'default', 'unrelated': ''}",
])
def test_safe_scoped_bindings_and_unrelated_values_pass(body):
    imports = dedent("""
        from menhir.domain.namespace import normalize_namespace, namespace_to_group_id as group
        from menhir.domain.namespace import namespace_to_group_ids as groups, stamped_namespace as stamp
        from menhir.domain import namespace as ns_domain
    """)
    assert findings_for(imports + body, SAMPLE) == []
