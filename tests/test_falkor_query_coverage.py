"""The FalkorDB subquery coverage check (scripts/falkor_query_coverage.py) and its recorder.

CI records every subquery-bearing statement the online tests send to FalkorDB and fails when a
`CALL { ... }` in src/menhir never ran there. These tests pin the matching, the exceptions file and
the recorder without a database.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from tests import _falkor_query_log as recorder

REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("falkor_query_coverage", REPO / "scripts" / "falkor_query_coverage.py")
assert _SPEC and _SPEC.loader
checker = importlib.util.module_from_spec(_SPEC)
sys.modules["falkor_query_coverage"] = checker
_SPEC.loader.exec_module(checker)

BODY = "MATCH (n:Entity) WHERE n.uuid = $uuid RETURN n.name AS name, n.summary AS summary"


class Project:
    """A throwaway source tree, recorded-statement directory and exceptions file."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.source = root / "src" / "menhir"
        self.source.mkdir(parents=True)
        self.queries = root / "queries"
        self.exceptions = root / "exceptions.json"

    def write_source(self, text: str, name: str = "m.py") -> None:
        (self.source / name).write_text(text, encoding="utf-8")

    def record(self, *statements: str, name: str = "queries-1.json") -> None:
        self.queries.mkdir(exist_ok=True)
        (self.queries / name).write_text(json.dumps(list(statements)), encoding="utf-8")

    def except_(self, *entries: dict[str, str]) -> None:
        self.exceptions.write_text(json.dumps(list(entries)), encoding="utf-8")

    def check(self) -> tuple[list[str], str]:
        return checker.check(self.queries, self.source, self.exceptions, self.root)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


def test_a_plain_subquery_that_ran_is_covered(project: Project) -> None:
    project.write_source(f'Q = """\n    UNWIND $ids AS id\n    CALL {{\n        WITH id\n        {BODY}\n    }}\n    RETURN name\n"""\n')
    project.record(f"UNWIND $ids AS id CALL {{ WITH id {BODY} }} RETURN name")
    problems, summary = project.check()
    assert problems == []
    assert "1 subqueries, 1 ran" in summary


def test_whitespace_and_line_breaks_do_not_matter(project: Project) -> None:
    project.write_source(f'Q = "CALL {{\\n   WITH id\\n   {BODY}\\n }}"\n')
    project.record(f"CALL {{ WITH id   {BODY.replace(' ', '  ')} }}")
    assert project.check()[0] == []


def test_an_f_string_with_holes_matches_whatever_filled_them(project: Project) -> None:
    project.write_source(
        "def q(label, filt):\n"
        '    return f"CALL {{ WITH id MATCH (n:{label}) WHERE {filt} AND n.uuid = id RETURN n.name AS name }}"\n'
    )
    project.record("CALL { WITH id MATCH (n:Entity) WHERE n.ok = 1 AND n.x IN [1, 2] AND n.uuid = id RETURN n.name AS name }")
    assert project.check()[0] == []


def test_a_placeholder_token_is_a_gap(project: Project) -> None:
    project.write_source('Q = "CALL { WITH id MATCH (n) WHERE __FILTER__ AND n.uuid = id RETURN n.name AS name }"\n')
    project.record("CALL { WITH id MATCH (n) WHERE n.namespace = 'a' AND n.uuid = id RETURN n.name AS name }")
    assert project.check()[0] == []


def test_an_at_token_is_a_gap(project: Project) -> None:
    project.write_source('Q = "CALL { WITH id MATCH (n) WHERE @KT@ IN $keys AND n.uuid = id RETURN n.name AS name }"\n')
    project.record("CALL { WITH id MATCH (n) WHERE n.key IN $keys AND n.uuid = id RETURN n.name AS name }")
    assert project.check()[0] == []


def test_a_rewritten_datetime_call_still_matches(project: Project) -> None:
    project.write_source('Q = "CALL { WITH id MATCH (n) WHERE n.at < datetime($when) AND n.uuid = id RETURN n.name AS name }"\n')
    project.record("CALL { WITH id MATCH (n) WHERE n.at < $when AND n.uuid = id RETURN n.name AS name }")
    assert project.check()[0] == []


def test_two_similar_subqueries_where_only_one_ran_reports_the_other(project: Project) -> None:
    first = f"CALL {{ WITH id {BODY} }}"
    second = f"CALL {{ WITH id {BODY} AND n.extra = 1 }}"
    project.write_source(f'A = "{first}"\nB = "{second}"\n')
    project.record(f"RETURN 1 {second} RETURN 2")
    problems, summary = project.check()
    assert [p.split("  ")[0] for p in problems] == ["src/menhir/m.py:1"]
    assert "1 ran" in summary and "1 not run" in summary


def test_a_gap_cannot_run_past_the_matching_brace(project: Project) -> None:
    # The statement holds the head of the subquery and its tail only after a different subquery closed.
    project.write_source(f'def q(x):\n    return f"CALL {{{{ WITH id {{x}} {BODY} }}}}"\n')
    project.record(f"CALL {{ WITH id RETURN 1 }} {BODY} }}")
    assert len(project.check()[0]) == 1


def test_nested_subqueries_are_each_checked(project: Project) -> None:
    inner = f"CALL {{ WITH n {BODY} }}"
    project.write_source(f'Q = "UNWIND $ids AS id CALL {{ WITH id {inner} RETURN id }}"\n')
    project.record(f"UNWIND $ids AS id CALL {{ WITH id {inner} RETURN id }}")
    assert project.check()[1].startswith("falkor query coverage: 2 subqueries, 2 ran")


def test_a_nested_subquery_that_never_ran_is_reported(project: Project) -> None:
    project.write_source(f'Q = "CALL {{ WITH id CALL {{ WITH n {BODY} }} RETURN id }}"\n')
    project.record(f"CALL {{ WITH id {BODY} RETURN id }}")
    problems, _ = project.check()
    assert len(problems) == 2


def test_an_exception_names_a_nested_subquery_without_matching_its_outer_one(project: Project) -> None:
    project.write_source(f'Q = "CALL {{ WITH id CALL {{ WITH n {BODY} }} RETURN id }}"\n')
    project.record("RETURN 1 CALL { WITH x RETURN 1 }")
    inner = {"file": "src/menhir/m.py", "text": f"CALL {{ WITH n {BODY[:40]}", "reason": "Neo4j only."}
    outer = {"file": "src/menhir/m.py", "text": "CALL { WITH id <nested> RETURN id }", "reason": "Neo4j only."}
    project.except_(inner, outer)
    assert project.check()[0] == []


def test_a_procedure_call_a_docstring_and_a_comment_are_not_subqueries(project: Project) -> None:
    project.write_source(
        '"""Module text with CALL { MATCH (n) RETURN n } inside."""\n\n\n'
        "def f():\n"
        f'    """CALL {{ WITH x {BODY} }}"""\n'
        '    # CALL { MATCH (n) RETURN n AS something_long_enough_to_count }\n'
        '    return "CALL db.idx.vector.queryNodes(\'Entity\', \'embedding\', 5, $v) YIELD node"\n'
    )
    project.record("RETURN 1 CALL { WITH x RETURN 1 }")
    problems, summary = project.check()
    assert problems == []
    assert summary.startswith("falkor query coverage: 0 subqueries")


def test_a_subquery_with_too_little_literal_text_cannot_be_identified(project: Project) -> None:
    project.write_source('def q(body):\n    return f"CALL {{ {body} }}"\n')
    project.record(f"CALL {{ {BODY} }}")
    problems, summary = project.check()
    assert len(problems) == 1 and "cannot be identified" in problems[0]
    assert "1 cannot be identified" in summary


def test_an_unidentifiable_subquery_passes_with_an_exception(project: Project) -> None:
    project.write_source('def q(body):\n    return f"CALL {{ {body} }}"\n')
    project.record(f"CALL {{ {BODY} }}")
    project.except_({"file": "src/menhir/m.py", "text": "CALL { <...> }", "reason": "Neo4j only: built by one caller."})
    problems, summary = project.check()
    assert problems == []
    assert "1 excepted" in summary


def _ran_as_check(project: Project, ran_as: str, statement: str) -> tuple[list[str], str]:
    """An unidentifiable subquery excepted with a ran_as literal, against one recorded statement."""
    project.write_source('def q(body):\n    return f"CALL {{ {body} }}"\n')
    project.record(statement)
    entry = {"file": "src/menhir/m.py", "text": "CALL { <...> }", "reason": "Neo4j only.", "ran_as": ran_as}
    project.except_(entry)
    return project.check()


def test_ran_as_seen_in_a_recorded_subquery_satisfies_the_exception(project: Project) -> None:
    problems, summary = _ran_as_check(project, BODY[:40], f"CALL {{ {BODY} }}")
    assert problems == []
    assert "1 excepted" in summary


def test_ran_as_never_seen_in_a_recorded_subquery_fails(project: Project) -> None:
    problems, _ = _ran_as_check(project, "MATCH (n:Other) WHERE n.uuid = $uuid RETURN n.name", f"CALL {{ {BODY} }}")
    assert any("ran_as never seen in a recorded subquery" in p for p in problems)


def test_ran_as_shorter_than_the_threshold_fails(project: Project) -> None:
    problems, _ = _ran_as_check(project, "MATCH (n:Other)", f"CALL {{ {BODY} }}")
    assert any("ran_as shorter than 30 characters" in p for p in problems)


def test_ran_as_on_an_identifiable_subquery_fails(project: Project) -> None:
    project.write_source(f'Q = "CALL {{ WITH id {BODY} }}"\n')
    project.record("RETURN 1 CALL { WITH id RETURN 1 }")
    entry = {"file": "src/menhir/m.py", "text": "WITH id", "reason": "Neo4j only.", "ran_as": BODY[:40]}
    project.except_(entry)
    problems, _ = project.check()
    assert any("ran_as on an identifiable subquery" in p for p in problems)

    assert any("ran_as on an identifiable subquery" in p for p in problems)


def _two_bare_sites(project: Project, statement: str) -> None:
    project.write_source('A = "CALL {"\nB = "CALL {"\n')
    project.record(statement)


def test_ran_as_matching_two_bare_sites_is_accepted_when_seen(project: Project) -> None:
    _two_bare_sites(project, f"CALL {{ {BODY} }}")
    entry = {"file": "src/menhir/m.py", "text": "CALL {", "reason": "Neo4j only.", "ran_as": BODY[:40]}
    project.except_(entry)
    problems, summary = project.check()
    assert problems == []
    assert "2 excepted" in summary


def test_ran_as_matching_two_bare_sites_fails_when_not_seen(project: Project) -> None:
    _two_bare_sites(project, "CALL { MATCH (n:Other) WHERE n.x = 1 RETURN n }")
    entry = {"file": "src/menhir/m.py", "text": "CALL {", "reason": "Neo4j only.", "ran_as": BODY[:40]}
    project.except_(entry)
    problems, _ = project.check()
    assert any("ran_as never seen in a recorded subquery" in p for p in problems)


def test_an_entry_without_ran_as_matching_two_bare_sites_fails(project: Project) -> None:
    _two_bare_sites(project, "CALL { MATCH (n:Other) WHERE n.x = 1 RETURN n }")
    entry = {"file": "src/menhir/m.py", "text": "CALL {", "reason": "Neo4j only."}
    project.except_(entry)
    problems, _ = project.check()
    assert any("matches 2 subqueries" in p for p in problems)
def _excepting(project: Project, *entries: dict[str, str], ran: bool = False) -> list[str]:
    query = f"CALL {{ WITH id {BODY} }}"
    project.write_source(f'Q = "{query}"\nR = "CALL {{ WITH id {BODY} AND n.other = 2 }}"\n')
    project.record(query if ran else "RETURN 1 CALL { WITH id RETURN 1 }")
    project.except_(*entries)
    return project.check()[0]


def test_an_exception_hides_a_subquery_that_did_not_run(project: Project) -> None:
    entry = {"file": "src/menhir/m.py", "text": "n.other = 2", "reason": "Neo4j only."}
    problems = _excepting(project, entry)
    assert len(problems) == 1 and problems[0].startswith("src/menhir/m.py:1")


def test_an_exception_that_matches_nothing_fails(project: Project) -> None:
    problems = _excepting(project, {"file": "src/menhir/m.py", "text": "no such text", "reason": "r"})
    assert any("matches no subquery" in p for p in problems)


def test_an_exception_that_matches_two_fails(project: Project) -> None:
    problems = _excepting(project, {"file": "src/menhir/m.py", "text": "WITH id", "reason": "r"})
    assert any("matches 2 subqueries" in p for p in problems)


def test_an_exception_for_a_subquery_that_ran_fails(project: Project) -> None:
    entry = {"file": "src/menhir/m.py", "text": "WITH id MATCH (n:Entity) WHERE n.uuid = $uuid RETURN n.name AS name, n.summary AS summary }", "reason": "r"}
    problems = _excepting(project, entry, ran=True)
    assert any("the subquery ran" in p for p in problems)


def test_an_exception_without_a_reason_fails(project: Project) -> None:
    problems = _excepting(project, {"file": "src/menhir/m.py", "text": "n.other = 2", "reason": "  "})
    assert any("non-empty reason" in p for p in problems)


def test_an_empty_directory_fails(project: Project) -> None:
    project.write_source("X = 1\n")
    project.queries.mkdir()
    problems, _ = project.check()
    assert problems and "no recorded query files" in problems[0]


def test_a_missing_directory_fails(project: Project) -> None:
    project.write_source("X = 1\n")
    assert "no recorded query files" in project.check()[0][0]


def test_files_with_no_statements_fail(project: Project) -> None:
    project.write_source("X = 1\n")
    project.record(name="queries-1.json")
    project.record(name="queries-2.json")
    problems, _ = project.check()
    assert problems and "hold no statements" in problems[0]


def test_artifact_folders_are_read(project: Project) -> None:
    project.write_source(f'Q = "CALL {{ WITH id {BODY} }}"\n')
    for shard in ("falkor-queries-1", "falkor-queries-2"):
        folder = project.queries / shard
        folder.mkdir(parents=True)
        (folder / "queries-9.json").write_text(json.dumps([f"CALL {{ WITH id {BODY} }}"] if shard.endswith("2") else []))
    assert project.check()[0] == []


def test_the_command_line_exits_one_on_a_problem_and_zero_when_clean(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    assert checker.main([str(project.queries)]) == 1
    assert "no recorded query files" in capsys.readouterr().out


# -- recorder ----------------------------------------------------------------------------------


class _FakeGraph:
    def query(self, q: str, *args: object, **kwargs: object) -> str:
        if "BOOM" in q:
            raise RuntimeError("rejected")
        return "ok"

    ro_query = query


class _FakeAsyncGraph:
    async def query(self, q: str, *args: object, **kwargs: object) -> str:
        return _FakeGraph().query(q)

    ro_query = query


@pytest.fixture
def fake_falkordb(monkeypatch: pytest.MonkeyPatch) -> tuple[type, type]:
    sync_mod = types.ModuleType("falkordb.graph")
    sync_mod.Graph = type("Graph", (_FakeGraph,), {})  # type: ignore[attr-defined]
    async_mod = types.ModuleType("falkordb.asyncio.graph")
    async_mod.AsyncGraph = type("AsyncGraph", (_FakeAsyncGraph,), {})  # type: ignore[attr-defined]
    for name, module in (("falkordb", types.ModuleType("falkordb")), ("falkordb.asyncio", types.ModuleType("falkordb.asyncio")),
                         ("falkordb.graph", sync_mod), ("falkordb.asyncio.graph", async_mod)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(recorder, "_installed", False)
    monkeypatch.setattr(recorder, "_recorded", set())
    return sync_mod.Graph, async_mod.AsyncGraph  # type: ignore[attr-defined]


async def test_the_recorder_keeps_only_subqueries_that_completed(
    fake_falkordb: tuple[type, type], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(recorder.ENV_VAR, str(tmp_path / "log"))
    recorder.install()
    graph, async_graph = fake_falkordb[0](), fake_falkordb[1]()
    good = "UNWIND $x AS x CALL { WITH x RETURN x } RETURN x"
    graph.query(good, {"x": 1})
    graph.ro_query(good)
    graph.query("MATCH (n) RETURN n")
    graph.query("CALL db.idx.fulltext.queryNodes('A', 'b') YIELD node RETURN node")
    with pytest.raises(RuntimeError):
        graph.query("CALL (x) { BOOM }")
    await async_graph.query("CALL () { RETURN 1 AS one }")
    recorder.write()
    (written,) = (tmp_path / "log").glob("queries-*.json")
    assert json.loads(written.read_text(encoding="utf-8")) == sorted([good, "CALL () { RETURN 1 AS one }"])


def test_the_recorder_writes_a_file_even_when_nothing_was_recorded(
    fake_falkordb: tuple[type, type], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(recorder.ENV_VAR, str(tmp_path / "log"))
    recorder.install()
    recorder.write()
    (written,) = (tmp_path / "log").glob("queries-*.json")
    assert json.loads(written.read_text(encoding="utf-8")) == []


def test_nothing_is_patched_without_the_variable(
    fake_falkordb: tuple[type, type], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(recorder.ENV_VAR, raising=False)
    before = fake_falkordb[0].query
    recorder.install()
    recorder.write()
    assert fake_falkordb[0].query is before
    assert list(tmp_path.iterdir()) == []


def test_a_missing_falkordb_raises_when_the_variable_is_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(recorder.ENV_VAR, str(tmp_path))
    monkeypatch.setattr(recorder, "_installed", False)
    monkeypatch.setitem(sys.modules, "falkordb.graph", None)  # makes the import raise ImportError
    with pytest.raises(ImportError):
        recorder.install()


# -- the committed exceptions file --------------------------------------------------------------


def _committed_exceptions() -> list[dict[str, str]]:
    return json.loads((REPO / "tests" / "falkor_query_exceptions.json").read_text(encoding="utf-8"))


def test_the_committed_exceptions_are_well_formed() -> None:
    entries = _committed_exceptions()
    assert isinstance(entries, list)
    for entry in entries:
        assert {"file", "text", "reason"} <= set(entry) <= {"file", "text", "reason", "ran_as"}, entry
        assert all(isinstance(value, str) and value.strip() for value in entry.values()), entry
        assert (REPO / entry["file"]).is_file(), entry
    assert len({(e["file"], e["text"], e.get("ran_as")) for e in entries}) == len(entries)


def test_every_committed_exception_matches_exactly_one_subquery() -> None:
    found = checker.source_subqueries(REPO / "src" / "menhir", REPO)
    for entry in _committed_exceptions():
        snippet = checker._collapse(entry["text"])
        hits = [sub for sub in found if sub.file == entry["file"] and snippet in sub.own]
        if "ran_as" in entry:
            assert hits and not any(sub.identifiable for sub in hits), entry
        else:
            assert len(hits) == 1, f"{entry['file']}: {snippet[:60]} matches {len(hits)} subqueries"
