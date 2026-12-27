"""E3 Phase 2: query map custody and statically cataloged View keyword bindings."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from textwrap import dedent, indent

import pytest

from tests._namespace_assignment_census import STAMP, findings_for
from tests._namespace_binding_contracts import FENCE, MAP_CONTRACT, SCOPE_NAMES, UNCHANGED_SCOPE
from tests.test_namespace_assignment_discipline import OWNER, _baseline, _compare, _owner_sources

pytestmark = pytest.mark.unit
PHASE2_BASELINE = Path(__file__).parent / "data" / "namespace_parameter_phase2_baseline.json"
SYNTHETIC_PATH = "view_write_repository_fixture.py"


def test_query_and_view_bindings_match_the_exact_reviewed_baseline() -> None:
    sources = _owner_sources(OWNER)
    assert {"episode_stamping.py", "view_write_repository_write.py"} <= {p.name for p in sources}
    rows = [
        row for path in sources
        for row in findings_for(path.read_text(encoding="utf-8"), path.name, include_contracts=True)
    ]
    phase2 = _baseline(PHASE2_BASELINE)
    assert sum(phase2.values()) <= 16, "Phase 2's reviewed pre-existing custody limits may only shrink"
    new, stale = _compare(rows, _baseline() + phase2)
    assert not (new or stale), "\n".join([
        "E3 Phase 2: review the additional namespace binding or retire the stale contract.",
        *(f"New: {line}" for line in new),
        *(f"Stale: {key!r} (remove {count})" for key, count in stale),
    ])


IMPORTS = dedent("""
    from menhir.domain.namespace import stamped_namespace as stamp
    from menhir.domain.namespace import tenant_scope_params as scopes, namespace_spellings as spellings
""")


def _scan(body: str):
    lines = body.splitlines(keepends=True)
    if lines and lines[0].strip() and not lines[0].startswith(" "):
        tail = dedent("".join(lines[1:]))
        body = lines[0] + (indent(tail, "    ") if lines[0].rstrip().endswith(":") else tail)
    return findings_for(IMPORTS + dedent(body), SYNTHETIC_PATH, include_contracts=True)


@pytest.mark.parametrize("source", [
    """self._execute("fixture", params={"namespace": stamp(incoming), **scopes(incoming)})""",
    """from menhir.domain import namespace as domain_ns
       self.neo4j.add_step("fixture", {**domain_ns.tenant_scope_params(incoming)})
    """,
    """params = {"label": "color", **scopes(incoming)}
       self._execute("fixture", params=params)
       self.neo4j.add_step("fixture", params)
    """,
    """scope_values = scopes(incoming)
       params = {"label": "shape", **scope_values}
       self._execute_view_mutation("fixture", params)
    """,
    """self._execute("fixture", **{"params": dict(tenant_namespaces=spellings(incoming))})""",
    """def write(self, namespace):
           same = namespace
           self._write_version(namespace=same)
           self._resolve_evidence_anchors(namespace=namespace)
           self._refresh_fact_provenance(namespace=same)
           self._replace_fact_provenance(namespace=namespace)
    """,
    """self.neo4j.execute("fixture", params=None)""",
    """self.neo4j.add_step("fixture", None)""",
    """unrelated_widget(namespace="color palette")""",
])
def test_known_safe_producer_contracts_and_unrelated_keywords_pass(source) -> None:
    assert _scan(source) == []


@pytest.mark.parametrize(("source", "target", "expected"), [
    ("""self._execute("fixture", params={"namespace": incoming})""", "map['namespace']", STAMP),
    ("""self._execute("fixture", params=dict(tenant_namespaces=['default']))""",
     "map keyword['tenant_namespaces']", SCOPE_NAMES),
    ("""params['tenant_namespaces'] = incoming""", "params['tenant_namespaces']", SCOPE_NAMES),
    ("""self._execute_view_mutation("fixture", params=None)""",
     "self._execute_view_mutation keyword params", MAP_CONTRACT),
    ("""self._execute("fixture", params={**None})""",
     "self._execute keyword params **", MAP_CONTRACT),
    ("""self._execute("fixture", params=external_map)""",
     "self._execute keyword params", MAP_CONTRACT),
    ("""self._execute(*arguments)""", "self._execute positional params", MAP_CONTRACT),
    ("""self.neo4j.add_step(*arguments, {"label": "color"})""",
     "self.neo4j.add_step positional params", MAP_CONTRACT),
    ("""from other import *
       self._execute("fixture", params=dict(label="color"))
    """, "self._execute keyword params", MAP_CONTRACT),
    ("""self._execute("fixture", {"label": "color", **external_map})""",
     "self._execute positional params **", MAP_CONTRACT),
    ("""self.neo4j.execute("fixture", **options)""", "self.neo4j.execute keyword **", MAP_CONTRACT),
    ("""self.neo4j.execute("fixture", **{"params": external_map})""",
     "self.neo4j.execute keyword ** params", MAP_CONTRACT),
    ("""self._execute("fixture", namespace=stamp(incoming))""",
     "self._execute unexpected keyword namespace", "use params map"),
    ("""self._write_version(**options)""", "self._write_version keyword **", "explicit View keywords"),
    ("""self._execute("fixture", **{"namespace": stamp(incoming)})""",
     "self._execute keyword ** unexpected namespace", "use params map"),
    ("""scopes = other
       self._execute("fixture", params={**scopes(incoming)})
    """, "self._execute keyword params **", MAP_CONTRACT),
    ("""scope_values = scopes(incoming)
       scope_values.update(other)
       self._execute("fixture", params={**scope_values})
    """, "self._execute keyword params **", MAP_CONTRACT),
    ("""scope_values = scopes(incoming)
       alter(scope_values)
       self._execute("fixture", params=scope_values)
    """, "self._execute keyword params", MAP_CONTRACT),
    ("""params = {"label": "color"}
       if flag:
           params = other
       self.neo4j.add_step("fixture", params)
    """, "self.neo4j.add_step positional params", MAP_CONTRACT),
    ("""def write(self, namespace):
           params = {"label": "color"}
           def helper():
               alter(params)
           self._execute("fixture", params=params)
    """, "self._execute keyword params", MAP_CONTRACT),
    ("""def write(self, namespace):
           self._write_version(namespace=stamp(namespace))
    """, "self._write_version keyword namespace", UNCHANGED_SCOPE),
    ("""def write(self, namespace):
           self._resolve_evidence_anchors(namespace=namespace or '')
    """, "self._resolve_evidence_anchors keyword namespace", UNCHANGED_SCOPE),
    ("""self._diagnose_refusal(namespace_key=incoming)""",
     "self._diagnose_refusal keyword namespace_key", FENCE),
])
def test_bad_role_or_unproven_map_has_a_fail_fast_diagnostic(source, target, expected) -> None:
    rows = _scan(source)
    assert [(row.target, row.expected) for row in rows] == [(target, expected)]
    assert rows[0].line >= 4 and rows[0].path == SYNTHETIC_PATH
    assert rows[0].expression and expected in rows[0].description()


def test_legacy_diagnostic_tracks_changed_producer_use_not_just_the_call():
    raw = """
        params = {"label": "shape"}
        params.update({extra: "square"})
        self._execute("fixture", params=params)
    """
    first, = _scan(raw)
    moved, = _scan("\n\n" + raw)
    changed, = _scan(raw.replace("square", "triangle"))
    budget = Counter({first.key: 1})
    assert _compare([moved], budget) == ([], [])
    assert _compare([changed], budget) == ([changed.description()], [(first.key, 1)])


def test_legacy_key_tracks_the_condition_on_an_optional_map_update() -> None:
    raw = """
        params = {"label": "color"}
        if include_shape:
            params.update({"shape": "square"})
        self._execute("fixture", params=params)
    """
    first, = _scan(raw)
    changed, = _scan(raw.replace("if include_shape:", "if not include_shape:"))
    budget = Counter({first.key: 1})
    assert _compare([changed], budget) == ([changed.description()], [(first.key, 1)])


def test_legacy_key_tracks_nested_rebindings_without_a_value_read() -> None:
    raw = """
        def write(self, params):
            self._execute("fixture", params=params)
    """
    edited = """
        def write(self, params):
            def replace():
                nonlocal params
                params = {"label": "square"}
            self._execute("fixture", params=params)
    """
    first, = _scan(raw)
    changed, = _scan(edited)
    budget = Counter({first.key: 1})
    assert _compare([changed], budget) == ([changed.description()], [(first.key, 1)])
