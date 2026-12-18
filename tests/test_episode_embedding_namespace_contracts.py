"""E3: the episode embedding/backfill owner has no reviewed exceptions."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent, indent

import pytest

from tests._namespace_assignment_census import Finding, findings_for
from tests._namespace_binding_contracts import (
    EMBEDDING_OWNER_PREFIX,
    EXPLICIT_EMBEDDING_SCOPE,
    MAP_CONTRACT,
    UNCHANGED_FENCE_LIST,
    UNCHANGED_SCOPE,
)
from tests.test_namespace_assignment_discipline import OWNER

pytestmark = pytest.mark.unit
SOURCE = "episode_lifecycle_embedding.py"
IMPORTS = (
    "from menhir.domain.namespace import tenant_scope_params as scope_params, "
    "namespace_spellings as spellings\n"
)


def _embedding_sources(root: Path) -> list[Path]:
    return sorted(root.glob(f"{EMBEDDING_OWNER_PREFIX}*.py"))


def test_embedding_owner_has_no_namespace_binding_exceptions() -> None:
    sources = _embedding_sources(OWNER)
    assert SOURCE in {path.name for path in sources}
    rows = [
        row
        for path in sources
        for row in findings_for(path.read_text(encoding="utf-8"), path.name, include_contracts=True)
    ]
    assert not rows, "E3: the embedding owner has no exemptions:\n" + "\n".join(
        row.description() for row in rows
    )


def test_embedding_owner_selector_covers_new_splits_without_other_lifecycle_owners(tmp_path: Path) -> None:
    included = {SOURCE, "episode_lifecycle_embedding_queue.py"}
    excluded = {
        "episode_lifecycle_processing.py",
        "episode_lifecycle_evidence.py",
        "episode_lifecycle_pending.py",
        "episode_lifecycle_ready.py",
        "episode_lifecycle_twins.py",
        "episode_maintenance.py",
        "projection_queue_reads.py",
    }
    for name in included | excluded:
        (tmp_path / name).write_text("params = {'group_id': 'blue'}", encoding="utf-8")
    assert {path.name for path in _embedding_sources(tmp_path)} == included


def _scan(body: str, path: str = SOURCE) -> list[Finding]:
    wrapped = "def backfill(self, namespace, namespaces):\n" + indent(dedent(body).strip() + "\n", "    ")
    return findings_for(IMPORTS + wrapped, path, include_contracts=True)


@pytest.mark.parametrize("body", [
    """
        read_scope = namespace
        options = {"limit": 3, **scope_params(read_scope)}
        self._execute("fixture", params=options)
    """,
    """
        self.neo4j.execute("fixture", **{"params": scope_params(namespace=namespace)})
    """,
    """
        self.neo4j.execute("fixture", {"namespaces": namespaces})
        scopes = namespaces
        self._execute("fixture", params=dict(namespaces=list(scopes)))
    """,
    """
        list_episodes_missing_content_embedding_falkor(repo, namespace=namespace)
        list_episodes_needing_reembed_falkor(repo, namespaces=list(namespaces))
        reembed_scope_state_falkor(repo, namespaces)
        reembed_scope_state_falkor(repo, namespaces=namespaces)
    """,
    """
        self.neo4j.execute("fixture", {"name": "blue"})
        unrelated_widget(namespace="blue", namespaces=["blue"])
    """,
])
def test_proved_scope_forwarding_and_unrelated_bindings_pass(body: str) -> None:
    assert _scan(body) == []


@pytest.mark.parametrize(("body", "target", "role"), [
    ("""self._execute("fixture", {"limit": 3, **scope_params(namespace or "blue")})""",
     "self._execute positional params ** tenant_scope_params namespace", UNCHANGED_SCOPE),
    ("""self._execute("fixture", params=scope_params(*options))""",
     "self._execute keyword params tenant_scope_params namespace", UNCHANGED_SCOPE),
    ("""self._execute("fixture", params={"tenant_namespaces": spellings(namespace)})""",
     "self._execute keyword params tenant_namespaces", "use tenant_scope_params for episode embedding"),
    ("""self._execute("fixture", params={"namespaces": spellings(namespace)})""",
     "self._execute keyword params namespaces", UNCHANGED_FENCE_LIST),
    ("""self.neo4j.execute("fixture", params={"namespaces": ["blue"]})""",
     "self.neo4j.execute keyword params namespaces", UNCHANGED_FENCE_LIST),
    ("""self.neo4j.execute("fixture", **{"namespaces": list(namespaces)})""",
     "self.neo4j.execute keyword ** unexpected namespaces", "use params map"),
    ("""self._execute("fixture", namespaces=list(namespaces))""",
     "self._execute unexpected keyword namespaces", "use params map"),
    ("""list_episodes_missing_content_embedding_falkor(repo, namespace="blue")""",
     "list_episodes_missing_content_embedding_falkor keyword namespace", UNCHANGED_SCOPE),
    ("""list_episodes_needing_reembed_falkor(repo, namespaces=sorted(namespaces))""",
     "list_episodes_needing_reembed_falkor keyword namespaces", UNCHANGED_FENCE_LIST),
    ("""
        for namespace in sample_names:
            break
        self._execute("fixture", params=scope_params(namespace))
    """, "self._execute keyword params tenant_scope_params namespace", UNCHANGED_SCOPE),
    ("""
        namespaces, note = palette
        scopes = namespaces
        self.neo4j.execute("fixture", params={"namespaces": list(scopes)})
    """, "self.neo4j.execute keyword params namespaces", UNCHANGED_FENCE_LIST),
    ("""
        with colors() as namespaces:
            reembed_scope_state_falkor(repo, namespaces)
    """, "reembed_scope_state_falkor positional namespaces", UNCHANGED_FENCE_LIST),
    ("""list_episodes_missing_content_embedding_falkor(repo, model="fixture")""",
     "list_episodes_missing_content_embedding_falkor missing namespace", EXPLICIT_EMBEDDING_SCOPE),
    ("""list_episodes_needing_reembed_falkor(repo, model="fixture")""",
     "list_episodes_needing_reembed_falkor missing namespaces", EXPLICIT_EMBEDDING_SCOPE),
    ("""reembed_scope_state_falkor(repo)""",
     "reembed_scope_state_falkor missing namespaces", EXPLICIT_EMBEDDING_SCOPE),
    ("""reembed_scope_state_falkor(repo, *options)""",
     "reembed_scope_state_falkor positional namespaces", UNCHANGED_FENCE_LIST),
    ("""reembed_scope_state_falkor(repo, **options)""",
     "reembed_scope_state_falkor keyword **", EXPLICIT_EMBEDDING_SCOPE),
    ("""
        list = make_palette
        self.neo4j.execute("fixture", params={"namespaces": list(namespaces)})
    """, "self.neo4j.execute keyword params namespaces", UNCHANGED_FENCE_LIST),
    ("""
        scopes = namespaces
        if flag:
            scopes = other
        reembed_scope_state_falkor(repo, scopes)
    """, "reembed_scope_state_falkor positional namespaces", UNCHANGED_FENCE_LIST),
    ("""
        options = {"namespaces": list(namespaces)}
        options.update(extra)
        self.neo4j.execute("fixture", params=options)
    """, "self.neo4j.execute keyword params", MAP_CONTRACT),
])
def test_embedding_role_mistakes_fail_at_the_binding(body: str, target: str, role: str) -> None:
    row, = _scan(body)
    assert (row.path, row.scope, row.target, row.expected) == (SOURCE, "backfill", target, role)
    assert row.line >= 3 and row.expression and role in row.description()


def test_embedding_only_roles_do_not_change_other_owner_censuses() -> None:
    body = """
        self.neo4j.execute("fixture", params={"namespaces": ["blue"]})
        list_episodes_missing_content_embedding_falkor(repo, namespace="blue")
    """
    assert len(_scan(body, "src/menhir/infrastructure/episode_lifecycle_embedding_queue.py")) == 2
    assert _scan(body, "episode_stamping.py") == []
    assert _scan(body, "episode_lifecycle_processing.py") == []
