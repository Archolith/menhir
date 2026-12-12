"""No FalkorDB query puts a pattern comprehension over a lambda variable inside a lambda (#1229).

FalkorDB evaluates ``any(x IN nodes WHERE size([(e)-[:M]->(x) | e]) > 0)`` without binding ``x``
inside the pattern, so the pattern matches graph-wide. Neo4j is unaffected. The safe shape projects
the predicate per node (``UNWIND nodes AS x WITH n, x, (<pred x>) AS r WITH n, collect(r) AS rs``)
and folds the list.

``find_lambda_pattern_violations`` is a text heuristic over a rendered query, not a Cypher parser.
Limits: it recognises ``any/all/none/single(v IN ...  WHERE ...)``, ``[v IN ... WHERE|| ...]`` and
``reduce(acc = .., v IN ...|...)`` openers; it examines only the lambda BODY (text after the
list expression's WHERE, or after ``|`` for reduce / list-comprehension mapping), looks for
``[(`` pattern comprehensions there, and flags the lambda variable appearing in the pattern part
(before the comprehension's top-level ``|``) as a bare identifier. It does not track variable
shadowing, string literals containing brackets, or patterns written without a leading ``[(``. It
checks only the queries rendered below, so a new builder must be added to ``_rendered_queries``.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from typing import Any

import pytest

from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import (
    destructive_retention_allowed_cypher,
    source_retention_protected_cypher,
)

_OPENER = re.compile(
    r"\b(?:any|all|none|single)\(\s*(\w+)\s+IN\b|\[\s*(\w+)\s+IN\b|\breduce\(\s*\w+\s*=[^,]*,\s*(\w+)\s+IN\b"
)


def _match_close(text: str, start: int) -> int:
    """Index of the bracket closing the one at ``text[start]`` (``len(text)`` when unbalanced)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for i in range(start, len(text)):
        ch = text[i]
        if ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                return i
    return len(text)


def _top_level_index(text: str, pattern: str) -> int:
    """First index of regex ``pattern`` in ``text`` outside any bracket, or -1."""
    depth = 0
    rx = re.compile(pattern)
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and rx.match(text, i):
            return i
    return -1


def find_lambda_pattern_violations(query: str) -> list[str]:
    """Lambda variables whose iteration body holds a pattern comprehension that names them."""
    hits: list[str] = []
    for opener in _OPENER.finditer(query):
        var = next(g for g in opener.groups() if g)
        open_at = opener.start()
        bracket = "[" if query[open_at] == "[" else "("
        if bracket == "(":
            open_at = query.index("(", open_at)
        close = _match_close(query, open_at)
        inner = query[opener.end():close]
        cut = _top_level_index(inner, r"WHERE\b|\|")
        if cut < 0:
            continue
        body = inner[cut:]
        for pc in re.finditer(r"\[\s*\(", body):
            pc_close = _match_close(body, pc.start())
            content = body[pc.start() + 1:pc_close]
            bar = _top_level_index(content, r"\|")
            pattern = content if bar < 0 else content[:bar]
            if re.search(rf"(?<![\w.]){re.escape(var)}(?!\w)", pattern):
                hits.append(f"{var}: [{pattern.strip()}]")
    return hits


def test_detector_flags_the_issue_shape() -> None:
    bad = "WITH n, [n] AS nodes RETURN any(x IN nodes WHERE size([(e)-[:M]->(x) | e]) > 0) AS v"
    assert find_lambda_pattern_violations(bad) == ["x: [(e)-[:M]->(x)]"]
    assert find_lambda_pattern_violations(
        "RETURN [x IN nodes WHERE size([(e)-[:M]->(x) | e]) > 0]"
    )
    assert find_lambda_pattern_violations(
        "RETURN reduce(acc = [], r IN xs | acc + [(r)-[:M]->(t) | t])"
    )


def test_detector_accepts_projection_shape_and_outer_bound_patterns() -> None:
    good = (
        "UNWIND nodes AS x WITH n, x, (size([(e)-[:M]->(x) | e]) > 0) AS _r "
        "WITH n, collect(_r) AS _rs RETURN any(r IN _rs WHERE r)"
    )
    assert find_lambda_pattern_violations(good) == []
    # Pattern in the list expression (before WHERE) or naming only outer variables is fine.
    assert find_lambda_pattern_violations(
        "RETURN any(e IN [(e)-[:M]->(v) | e] WHERE e.flag)"
    ) == []
    assert find_lambda_pattern_violations(
        "RETURN any(x IN nodes WHERE size([(e)-[:M]->(n) | e]) > 0)"
    ) == []


@pytest.mark.parametrize(
    "fragment",
    [
        destructive_retention_allowed_cypher("x", native=True),
        source_retention_protected_cypher("x", native=True),
        memory_retired_cypher("x", native=True),
    ],
)
def test_native_helpers_are_flagged_when_wrapped_in_a_lambda(fragment: str) -> None:
    """The helpers' native output is what breaks; the detector must see it."""
    assert find_lambda_pattern_violations(f"RETURN all(x IN nodes WHERE {fragment})")


class _RecordingFalkor:
    """Stand-in repository: marked native, records queries, returns a probe row that passes."""

    cypher_engine = "falkor"

    def __init__(self) -> None:
        self.queries: list[str] = []

        class _Locks:
            @contextlib.contextmanager
            def hold(self, keys: Any) -> Iterator[None]:
                yield

        self.fence_locks = _Locks()

    def execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.queries.append(query)
        return [{
            "uuid": "u", "already": False, "retired_at": None, "retention_allowed": True,
            "structural": False, "is_view": False, "erased": False, "candidate": False,
            "in_flight": False, "user_flagged": False, "already_retired": False,
        }]


def _rendered_queries() -> dict[str, str]:
    from menhir.infrastructure.falkor_backend.publication_and_counting import (
        nominate_retire_candidates_falkor,
    )
    from menhir.infrastructure import memory_queries
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    rendered: dict[str, str] = {}
    captured: list[str] = []

    def execute(query: str, params: Any = None) -> list[dict[str, Any]]:
        captured.append(query)
        return []

    nominate_retire_candidates_falkor(
        execute,
        episode_pair_match=MemoryQueryRepository._EPISODE_PAIR_MATCH,
        tenant_params={},
        idle_days=1,
        max_edge_count=1,
        scan_cap=1,
    )
    rendered["nominate_retire_candidates_falkor"] = captured[0]
    store = _RecordingFalkor()
    MemoryQueryRepository(store).retire_memory("u")  # type: ignore[arg-type]
    for i, query in enumerate(store.queries):
        rendered[f"retire_memory[{i}]"] = query
    # Native erasure builders: they run past the recorder's canned row only as far as the query
    # text is built, so the text is captured and any later failure is irrelevant to this guard.
    for name, call in (
        (
            "erase_in_namespace",
            lambda repo: repo._delete_memory_with_scalar_cascade_in_namespace(
                "u", operation_id="op", namespace_key="k"
            ),
        ),
        (
            "delete_namespace",
            lambda repo: repo.delete_namespace_with_scalar_cascade("g", "ns", operation_id="op"),
        ),
    ):
        erasure_store = _RecordingFalkor()
        with contextlib.suppress(Exception):
            call(MemoryQueryRepository(erasure_store))  # type: ignore[arg-type]
        for i, query in enumerate(erasure_store.queries):
            rendered[f"{name}[{i}]"] = query
    rendered["namespace_erase_predicate_native"] = memory_queries._NAMESPACE_ERASE_PREDICATE_NATIVE
    rendered["namespace_subordinates_call_native"] = (
        memory_queries._NAMESPACE_SUBORDINATES_CALL_NATIVE
    )
    return rendered


def test_rendered_falkor_queries_have_no_lambda_pattern_comprehension() -> None:
    rendered = _rendered_queries()
    # Nomination, both retire_memory statements, the two erasure builders and the two constants:
    # a builder that silently stopped rendering must fail here rather than pass vacuously.
    for expected in (
        "nominate_retire_candidates_falkor", "retire_memory[0]", "retire_memory[1]",
        "erase_in_namespace[0]", "delete_namespace[0]",
        "namespace_erase_predicate_native", "namespace_subordinates_call_native",
    ):
        assert expected in rendered, expected
    offenders = {
        name: hits for name, query in rendered.items()
        if (hits := find_lambda_pattern_violations(query))
    }
    assert not offenders, offenders
