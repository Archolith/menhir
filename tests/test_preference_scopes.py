"""Regression tests for preference evidence, scope, lifecycle, and graph transport."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from menhir.domain.preference import Preference, effective_scope, preference_key
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.preference_scopes import (
    preference_scopes,
    resolve_preference,
)
from tests._erasure_fence_fakes import admit_copies


def _project(name: str, **kwargs) -> Preference:
    return Preference("project", name, project_ids={name: name}, **kwargs)


def test_exact_text_and_distinct_origins_only() -> None:
    assert preference_key("Use Foo") != preference_key("Use foo")
    assert preference_key("use spaces") != preference_key("use tabs")
    assert preference_key("Use Foo") == preference_key(" Use Foo ")
    graph = MagicMock()
    graph.neo4j.execute.return_value = [
        {"project": "a", "project_id": "1", "repository": "git@host:team/a.git"},
        {"project": "clone", "project_id": "2", "repository": "https://host/team/a"},
    ]
    pref = resolve_preference(graph, Preference("general", "a", source_projects=[
        {"project": "clone", "sessions": 20, "inferred": True},
        {"project": "missing", "sessions": 3, "inferred": False},
    ]))
    assert pref.unmatched and pref.source_projects[-1]["project"] is None
    assert pref.applies_to == "project"
    assert pref.project_ids["a"] == pref.project_ids["clone"]
    assert "team/a" not in pref.to_json()
    unknown = resolve_preference(graph, Preference("project", "missing", explicit=True))
    assert unknown.project is None and unknown.applies_to == "unknown"
    assert effective_scope([("1", unknown), ("2", _project("a"))], "a")["applies_to"] == "unknown"


def test_recompute_after_retirement_and_explicit_correction() -> None:
    live = [(str(i), _project("a")) for i in range(10)]
    assert effective_scope(live, "b")["applies_to"] == "project"
    assert not effective_scope(live, "b")["applies_here"]
    live.append(("10", _project("b")))
    assert effective_scope(live, "c")["applies_here"]
    live.append(("11", _project("b", explicit=True)))
    live.append(("12", _project("c")))
    assert not effective_scope(live, "c")["applies_here"]
    assert effective_scope(live, "c")["projects"] == ["b"]
    assert effective_scope(live, "b")["explicit"]
    live.append(("13", Preference("general", explicit=True)))
    assert effective_scope(live, None)["applies_here"]
    del live[10:]
    assert effective_scope(live, "c")["applies_to"] == "project"


def test_fenced_episode_write_keeps_metadata_on_source() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = admit_copies(MagicMock())
    pref = _project("a")
    repo.create_pending_episode(
        episode_uuid="a", name="demo", content="use tabs", session_id="s", user_id="u",
        source="mcp", source_confidence=0.8, namespace="one", preference=pref,
    )
    query, kwargs = repo.neo4j.execute.call_args
    assert "ON CREATE SET" in query[0] and "n.preference_json = $preference_json" in query[0]
    params = kwargs["params"]
    assert params["preference_key"] == preference_key("use tabs")
    assert params["episode_type"] == "PREFERENCE"
    assert Preference.from_json(params["preference_json"]) == pref
    assert not params["user_flagged"] and not params["bootstrap_scope"]


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_batch_separates_namespaces_conditions_and_ambiguous_entities(engine: str) -> None:
    def row(uuid, pref, namespace="one"):
        return {
            "uuid": uuid, "twin": "t" + uuid, "pref": "key", "metadata": pref.to_json(),
            "created": uuid, "namespace_stamp": namespace,
        }

    graph = SimpleNamespace(neo4j=type("Store", (), {"cypher_engine": engine})())
    graph.neo4j.execute = MagicMock(side_effect=[
        [{"twin": "t1", "entity": "e", "namespace_stamp": "one"},
         {"twin": "t1", "entity": "hub", "namespace_stamp": "one"},
         {"twin": "t0", "entity": "hub", "namespace_stamp": "one"}],
        [{"pref": "key"}],
        [row("0", Preference("situation", situation="on call", project_ids={"b": "b"})),
         row("1", _project("a")), row("2", _project("b"), "two"),
         row("3", _project("c"), "two")],
        [row("4", _project("a"))],
    ])
    scopes = preference_scopes(graph, ["e", "hub", "0", "1", "2", "t1", "4"], namespace=None, project=None)
    assert scopes["1"] == scopes["t1"] == scopes["e"] == scopes["4"]
    assert scopes["1"]["memory_ids"] == ["1", "4"]
    assert scopes["1"]["applies_to"] == "project"
    assert scopes["0"]["applies_to"] == "situation"
    assert scopes["2"]["applies_to"] == "general"
    assert scopes["hub"]["applies_here"] is False
    assert "e.type = 'PREFERENCE'" in graph.neo4j.execute.call_args_list[0].args[0]
    for call in graph.neo4j.execute.call_args_list[-2:]:
        query = call.args[0]
        assert "memory_retired" in query and "ErasureMarker" in query
        assert "EvidenceNamespaceFence" in query and "GONE" in query
        assert "tenant_namespaces" in query
    assert "n.scope = 'PERSISTENT'" in graph.neo4j.execute.call_args.args[0]


@pytest.mark.online
def test_falkor_preference_live_sources(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    with closing(FalkorLiteRepository(tmp_path / "preference.rdb")) as store:
        graph = MemoryGraphAdapter(store)
        for project in ("a", "b"):
            store.execute(
                """CREATE (:Entity {structure_role:'project', structure_project:$p,
                                    structure_project_id:$p})""", {"p": project},
            )
            pref = resolve_preference(graph, Preference("project", project))
            graph.create_pending_episode(
                episode_uuid=project, name="demo", content="use spaces", session_id="s", user_id="u",
                source="mcp", source_confidence=1.0, namespace="one", preference=pref,
            )
        assert graph.preference_scopes(["a"], namespace="one", project="b")["a"]["applies_here"]
        assert not graph.preference_scopes(["a"], namespace="two", project="a")
        store.execute("MATCH (n:Episodic {uuid:'b'}) SET n.memory_retired=true", {})
        assert not graph.preference_scopes(["a"], namespace="one", project="b")["a"]["applies_here"]
        store.execute("MATCH (n:Episodic {uuid:'b'}) DETACH DELETE n", {})
        assert graph.preference_scopes(["a"], namespace="one", project="b")["a"]["memory_ids"] == ["a"]


def test_incomplete_history_cannot_silently_discard_a_correction(monkeypatch) -> None:
    monkeypatch.setattr("menhir.infrastructure.preference_scopes._MAX_EVIDENCE", 1)
    graph = MagicMock()
    graph.neo4j.execute.side_effect = [[], [{"pref": "same"}], [{}, {}]]
    with pytest.raises(RuntimeError, match="exceeded"):
        preference_scopes(graph, ["a"], namespace="one", project=None)


def test_explicit_situation_corrects_old_general_hits_until_erased(monkeypatch):
    rows = []
    def add(uuid, pref):
        rows.append(dict(uuid=uuid, twin="t"+uuid, aliases=set(), owner="team", pref="key",
                         metadata=pref.to_json(), created=uuid))

    add("1", _project("a"))
    add("2", _project("b"))
    add("3", Preference("situation", situation="only in tests", explicit=True, project_ids={}))
    add("4", _project("c"))
    monkeypatch.setattr("menhir.infrastructure.preference_scopes._observations", lambda *_: rows)
    scopes = preference_scopes(None, ["1", "t2", "3", "4"], namespace="team", project=None)
    assert scopes["1"] == scopes["t2"] == scopes["3"] == scopes["4"]
    assert scopes["1"]["situation"] == "only in tests"
    assert not scopes["1"]["applies_here"]
    rows.pop(2)
    assert preference_scopes(None, ["1"], namespace="team", project=None)["1"]["applies_here"]


def test_direct_source_and_twin_win_over_unrelated_mentions(monkeypatch):
    rows = [
        dict(uuid="direct", twin="t", aliases=set(), owner="team", pref="key",
             metadata=_project("a").to_json(), created="1"),
        dict(uuid="other", twin="o", aliases={"direct", "t"}, owner="team", pref="other",
             metadata=Preference("general", explicit=True, project_ids={}).to_json(), created="2"),
    ]
    monkeypatch.setattr("menhir.infrastructure.preference_scopes._observations", lambda *_: rows)
    scopes = preference_scopes(None, ["direct", "t", "other"], namespace="team", project=None)
    assert scopes["other"]["applies_here"]
    assert scopes["direct"] == scopes["t"]
    assert not scopes["direct"]["applies_here"]
    assert scopes["direct"]["memory_ids"] == ["direct"]
